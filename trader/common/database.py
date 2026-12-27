"""Neon-compatible PostgreSQL & local SQLite durable storage for dual-market paper trading.

Supports:
- PostgresStore (Neon PostgreSQL via DATABASE_URL with sslmode=require).
- SQLiteStore (stdlib sqlite3 backend with identical schema for local/isolated tests).
- Safe, additive, idempotent migrations from local JSON files (never overwrites or drops data).
"""

import copy
import datetime
import json
import os
import re
import sqlite3
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse


SCHEMA_VERSION = 1

POSTGRES_DDL = (
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        applied_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS portfolios (
        market TEXT PRIMARY KEY,
        currency TEXT NOT NULL,
        initial_capital DOUBLE PRECISION NOT NULL,
        cash DOUBLE PRECISION NOT NULL,
        payload_json TEXT NOT NULL,
        updated_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS simulated_orders (
        approval_id TEXT PRIMARY KEY,
        market TEXT NOT NULL,
        symbol TEXT NOT NULL,
        side TEXT NOT NULL,
        qty DOUBLE PRECISION NOT NULL,
        status TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS trades (
        trade_id TEXT PRIMARY KEY,
        market TEXT NOT NULL,
        approval_id TEXT UNIQUE,
        symbol TEXT NOT NULL,
        side TEXT NOT NULL,
        qty INTEGER NOT NULL,
        price DOUBLE PRECISION NOT NULL,
        charges DOUBLE PRECISION NOT NULL DEFAULT 0,
        slippage DOUBLE PRECISION NOT NULL DEFAULT 0,
        date_local TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS scan_slots (
        market TEXT NOT NULL,
        slot_key TEXT NOT NULL,
        scan_id TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at_utc TEXT NOT NULL,
        PRIMARY KEY (market, slot_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS scan_logs (
        scan_id TEXT PRIMARY KEY,
        market TEXT NOT NULL,
        date_local TEXT NOT NULL,
        status TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS signals (
        signal_key TEXT PRIMARY KEY,
        market TEXT NOT NULL,
        symbol TEXT NOT NULL,
        action TEXT NOT NULL,
        candle_timestamp TEXT,
        date_local TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS approval_tickets (
        approval_id TEXT PRIMARY KEY,
        market TEXT NOT NULL,
        symbol TEXT NOT NULL,
        side TEXT NOT NULL,
        status TEXT NOT NULL,
        date_local TEXT NOT NULL,
        notified_telegram INTEGER NOT NULL DEFAULT 0,
        notified_email INTEGER NOT NULL DEFAULT 0,
        payload_json TEXT NOT NULL,
        updated_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS decisions (
        approval_id TEXT PRIMARY KEY,
        market TEXT NOT NULL,
        symbol TEXT NOT NULL,
        status TEXT NOT NULL,
        date_local TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        decided_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS runtime_state (
        state_key TEXT PRIMARY KEY,
        payload_json TEXT NOT NULL,
        updated_at_utc TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_trades_market_date ON trades (market, date_local)",
    "CREATE INDEX IF NOT EXISTS idx_tickets_market_status ON approval_tickets (market, status)",
    "CREATE INDEX IF NOT EXISTS idx_scans_market_date ON scan_logs (market, date_local)",
)


class DatabaseError(RuntimeError):
    """Raised on database configuration, migration, constraint, or integrity errors."""


_SENSITIVE_PARAM_KEYS = frozenset({
    "password", "passwd", "pwd", "secret", "token", "api_key", "apikey",
    "sslpassword", "sslkey", "sslcert", "sslrootcert",
})


def utc_now_iso():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def normalize_neon_dsn(dsn):
    """Validate PostgreSQL DSN and enforce sslmode=require for non-local hosts (Neon)."""
    raw = str(dsn or "").strip()
    if not raw:
        raise DatabaseError("DATABASE_URL is empty")
    if raw.startswith("postgres://"):
        raw = "postgresql://" + raw[len("postgres://"):]
    parsed = urlparse(raw)
    if parsed.scheme not in ("postgresql", "postgres"):
        raise DatabaseError("Unsupported Postgres URL scheme: %r" % parsed.scheme)
    host = (parsed.hostname or "").lower()
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if host not in ("localhost", "127.0.0.1", "::1") and "sslmode" not in params:
        params["sslmode"] = "require"
    return urlunparse(parsed._replace(query=urlencode(params)))


def redact_dsn(dsn):
    """Strip credentials and sensitive query params from a database URL before logging."""
    try:
        parsed = urlparse(str(dsn or "").strip())
        if parsed.scheme not in ("postgresql", "postgres"):
            return "<redacted-dsn>"
        netloc = parsed.hostname or ""
        if parsed.port:
            netloc = "%s:%d" % (netloc, parsed.port)
        if parsed.username or parsed.password:
            user_part = "[REDACTED]" if parsed.password else (parsed.username or "user")
            if parsed.password:
                netloc = "%s:[REDACTED]@%s" % (user_part, netloc)
            else:
                netloc = "%s@%s" % (user_part, netloc)
        if parsed.query:
            clean_q = [
                (k, "[REDACTED]" if k.lower() in _SENSITIVE_PARAM_KEYS else v)
                for k, v in parse_qsl(parsed.query, keep_blank_values=True)
            ]
            parsed = parsed._replace(query=urlencode(clean_q))
        if netloc or parsed.path:
            return urlunparse(parsed._replace(netloc=netloc))
    except Exception:
        pass
    return "<redacted-dsn>"


def sanitize_db_error(exc_or_text, *, dsn=None, extra_secrets=None):
    """Scrub DATABASE_URL, passwords, tokens, and connection secrets from exception text."""
    text = str(exc_or_text or "")
    candidates = []
    for raw_u in (dsn, os.environ.get("DATABASE_URL", "")):
        u = str(raw_u or "").strip()
        if not u:
            continue
        candidates.append((u, redact_dsn(u)))
        try:
            norm = normalize_neon_dsn(u)
            if norm != u:
                candidates.append((norm, redact_dsn(norm)))
        except Exception:
            pass
        try:
            parsed = urlparse(u if not u.startswith("postgres://") else "postgresql://" + u[len("postgres://"):])
            for sec in (parsed.password, unquote(parsed.password or "")):
                if sec:
                    candidates.append((sec, "[REDACTED]"))
            for k, v in parse_qsl(parsed.query or "", keep_blank_values=True):
                if k.lower() in _SENSITIVE_PARAM_KEYS and v:
                    candidates.append((v, "[REDACTED]"))
                    candidates.append((unquote(v), "[REDACTED]"))
        except Exception:
            pass

    for sec in (extra_secrets or ()):
        s = str(sec or "")
        if s:
            candidates.append((s, "[REDACTED]"))

    # Replace longer strings (full URLs) before shorter substrings (passwords)
    for secret, replacement in sorted(candidates, key=lambda pair: len(pair[0]), reverse=True):
        if secret:
            text = text.replace(secret, replacement)

    # Generic URI credentials scrubbing (handles arbitrary/embedded DSNs)
    text = re.sub(
        r"(?i)\b((?:postgres(?:ql)?|mysql|redis|amqps?|https?)://)([^:\s/@\"']+):([^@\s/\"']+)@",
        r"\1[REDACTED]:[REDACTED]@",
        text,
    )
    text = re.sub(
        r"(?i)\b((?:postgres(?:ql)?|mysql|redis|amqps?)://)([^@\s/\"']+)@",
        r"\1[REDACTED]@",
        text,
    )
    # Sensitive URL query params
    text = re.sub(
        r"(?i)([?&](?:password|passwd|pwd|secret|token|api_key|apikey|sslpassword|sslkey|sslcert|sslrootcert)=)[^&\s'\"<>]+",
        r"\1[REDACTED]",
        text,
    )
    # Libpq / key=value connection details
    text = re.sub(
        r"(?i)\b(password|passwd|pwd|sslpassword|sslkey|secret|token|api_key|apikey|user|username)\s*=\s*(?:'[^']*'|\"[^\"]*\"|[^\s,;)]+)",
        r"\1=[REDACTED]",
        text,
    )
    return text


def _open_postgres_connection(dsn):
    """Connect to PostgreSQL via psycopg (v3) or psycopg2."""
    safe_dsn = normalize_neon_dsn(dsn)
    try:
        import psycopg  # type: ignore
        return psycopg.connect(safe_dsn)
    except ImportError:
        pass
    try:
        import psycopg2  # type: ignore
        return psycopg2.connect(safe_dsn)
    except ImportError:
        raise DatabaseError(
            "PostgreSQL driver (psycopg or psycopg2) is not installed; "
            "install trader/render/requirements.txt for Neon connectivity."
        )


class DualMarketStore(object):
    """Transactional persistence backend shared across India NSE and US paper engines."""

    backend_name = "abstract"

    def ensure_schema(self):
        raise NotImplementedError

    def healthcheck(self):
        raise NotImplementedError

    def load_portfolio(self, market):
        raise NotImplementedError

    def save_portfolio(self, market, portfolio_doc, *, only_if_absent=False):
        raise NotImplementedError

    def load_orders(self, market):
        raise NotImplementedError

    def record_execution(self, market, order_rec, trade_rec, portfolio_doc, decision_rec):
        raise NotImplementedError

    def record_rejection(self, market, approval_id, decision_rec, note="User rejected", decided_at_ist=""):
        raise NotImplementedError

    def has_scan_slot(self, market, slot_key):
        raise NotImplementedError

    def save_scan_bundle(self, market, scan_record, signals, new_tickets, slot_key=None):
        raise NotImplementedError

    def load_scans(self, market, date_local=None):
        raise NotImplementedError

    def load_signals(self, market, date_local=None):
        raise NotImplementedError

    def load_tickets(self, market, status=None, date_local=None):
        raise NotImplementedError

    def get_ticket(self, approval_id):
        raise NotImplementedError

    def mark_ticket_notified(self, approval_id, *, channel, message_id=None, notified_at_ist=""):
        raise NotImplementedError

    def expire_ticket(self, approval_id, reason, decided_at_ist=""):
        raise NotImplementedError

    def load_decisions(self, market):
        raise NotImplementedError

    def get_runtime_state(self, state_key, default=None):
        raise NotImplementedError

    def set_runtime_state(self, state_key, doc):
        raise NotImplementedError


class _SqlStoreBase(DualMarketStore):
    """Shared ANSI/Postgres SQL store logic (parameterized `%s` or `?`)."""

    placeholder = "%s"
    supports_for_update = True
    is_postgres = True

    def _connect(self):
        raise NotImplementedError

    def _exec(self, cur, sql, params=()):
        if self.placeholder != "%s":
            sql = sql.replace("%s", self.placeholder)
        cur.execute(sql, params)
        return cur

    def _run_tx(self, fn):
        conn = self._connect()
        try:
            cur = conn.cursor()
            result = fn(cur)
            conn.commit()
            return result
        except DatabaseError:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            raise DatabaseError(sanitize_db_error(exc, dsn=getattr(self, "dsn", None))) from None
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def ensure_schema(self):
        now = utc_now_iso()

        def _tx(cur):
            for stmt in POSTGRES_DDL:
                self._exec(cur, stmt)
            self._exec(
                cur,
                "INSERT INTO schema_migrations (version, name, applied_at_utc) VALUES (%s, %s, %s) "
                "ON CONFLICT (version) DO NOTHING",
                (SCHEMA_VERSION, "initial_dual_market_schema", now),
            )
            return True

        return self._run_tx(_tx)

    def healthcheck(self):
        def _tx(cur):
            self._exec(cur, "SELECT version FROM schema_migrations WHERE version = %s", (SCHEMA_VERSION,))
            row = cur.fetchone()
            return {"ok": True, "backend": self.backend_name, "schema_version": row[0] if row else 0}

        return self._run_tx(_tx)

    def load_portfolio(self, market):
        def _tx(cur):
            self._exec(cur, "SELECT payload_json FROM portfolios WHERE market = %s", (market,))
            row = cur.fetchone()
            return json.loads(row[0]) if row else None

        return self._run_tx(_tx)

    def save_portfolio(self, market, portfolio_doc, *, only_if_absent=False):
        now = utc_now_iso()
        ccy = str(portfolio_doc.get("currency") or ("INR" if market == "india" else "USD")).upper()
        init_cap = float(portfolio_doc.get("initial_capital", portfolio_doc.get("cash", 0.0)))
        cash = float(portfolio_doc.get("cash", 0.0))
        payload = json.dumps(portfolio_doc)

        def _tx(cur):
            if only_if_absent:
                self._exec(
                    cur,
                    """
                    INSERT INTO portfolios (market, currency, initial_capital, cash, payload_json, updated_at_utc)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (market) DO NOTHING
                    """,
                    (market, ccy, init_cap, cash, payload, now),
                )
                return getattr(cur, "rowcount", 1) != 0
            self._exec(
                cur,
                """
                INSERT INTO portfolios (market, currency, initial_capital, cash, payload_json, updated_at_utc)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (market) DO UPDATE SET
                    currency = EXCLUDED.currency,
                    initial_capital = EXCLUDED.initial_capital,
                    cash = EXCLUDED.cash,
                    payload_json = EXCLUDED.payload_json,
                    updated_at_utc = EXCLUDED.updated_at_utc
                """,
                (market, ccy, init_cap, cash, payload, now),
            )
            return True

        return self._run_tx(_tx)

    def load_orders(self, market):
        def _tx(cur):
            self._exec(
                cur,
                "SELECT payload_json FROM simulated_orders WHERE market = %s ORDER BY created_at_utc ASC",
                (market,),
            )
            return [json.loads(r[0]) for r in cur.fetchall()]

        return self._run_tx(_tx)

    def record_execution(self, market, order_rec, trade_rec, portfolio_doc, decision_rec):
        """Atomically record single-use order, trade, decision, ticket status, and updated portfolio."""
        aid = str(order_rec["approval_id"])
        now = utc_now_iso()
        ccy = str(portfolio_doc.get("currency") or ("INR" if market == "india" else "USD")).upper()
        init_cap = float(portfolio_doc.get("initial_capital", 0.0))
        cash = float(portfolio_doc.get("cash", 0.0))
        lock_suffix = " FOR UPDATE" if self.supports_for_update else ""

        def _tx(cur):
            self._exec(cur, "SELECT status FROM decisions WHERE approval_id = %s" + lock_suffix, (aid,))
            existing_dec = cur.fetchone()
            if existing_dec:
                raise DatabaseError("Approval ID %s already decided (%s)" % (aid, existing_dec[0]))

            self._exec(cur, "SELECT 1 FROM simulated_orders WHERE approval_id = %s" + lock_suffix, (aid,))
            if cur.fetchone():
                raise DatabaseError("Approval ID %s already consumed in simulated_orders" % aid)

            self._exec(
                cur,
                """
                INSERT INTO simulated_orders (approval_id, market, symbol, side, qty, status, payload_json, created_at_utc)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    aid,
                    market,
                    str(order_rec["symbol"]).upper(),
                    str(order_rec["side"]).lower(),
                    float(order_rec["qty"]),
                    str(order_rec.get("status", "SIMULATED")),
                    json.dumps(order_rec),
                    str(order_rec.get("created_at") or now),
                ),
            )

            self._exec(
                cur,
                """
                INSERT INTO trades (trade_id, market, approval_id, symbol, side, qty, price, charges, slippage, date_local, payload_json, created_at_utc)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    str(trade_rec["trade_id"]),
                    market,
                    aid,
                    str(trade_rec["symbol"]).upper(),
                    str(trade_rec["side"]).upper(),
                    int(trade_rec["qty"]),
                    float(trade_rec["price"]),
                    float(trade_rec.get("charges_inr", trade_rec.get("charges", 0.0))),
                    float(trade_rec.get("slippage_inr", trade_rec.get("slippage", 0.0))),
                    str(trade_rec.get("date_ist") or trade_rec.get("date_local") or ""),
                    json.dumps(trade_rec),
                    now,
                ),
            )

            self._exec(
                cur,
                """
                INSERT INTO decisions (approval_id, market, symbol, status, date_local, payload_json, decided_at_utc)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    aid,
                    market,
                    str(decision_rec["symbol"]).upper(),
                    str(decision_rec["status"]),
                    str(decision_rec.get("date_ist") or decision_rec.get("date_local") or ""),
                    json.dumps(decision_rec),
                    now,
                ),
            )

            self._exec(
                cur,
                """
                INSERT INTO portfolios (market, currency, initial_capital, cash, payload_json, updated_at_utc)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (market) DO UPDATE SET
                    currency = EXCLUDED.currency,
                    initial_capital = EXCLUDED.initial_capital,
                    cash = EXCLUDED.cash,
                    payload_json = EXCLUDED.payload_json,
                    updated_at_utc = EXCLUDED.updated_at_utc
                """,
                (market, ccy, init_cap, cash, json.dumps(portfolio_doc), now),
            )

            self._exec(cur, "SELECT payload_json FROM approval_tickets WHERE approval_id = %s", (aid,))
            t_row = cur.fetchone()
            if t_row:
                t_doc = json.loads(t_row[0])
                t_doc["status"] = "APPROVED"
                t_doc["decision_note"] = str(trade_rec["trade_id"])
                t_doc["decided_at_ist"] = decision_rec.get("decided_at_ist") or decision_rec.get("decided_at_local") or now
                self._exec(
                    cur,
                    "UPDATE approval_tickets SET status = %s, payload_json = %s, updated_at_utc = %s WHERE approval_id = %s",
                    ("APPROVED", json.dumps(t_doc), now, aid),
                )
            return True

        return self._run_tx(_tx)

    def record_rejection(self, market, approval_id, decision_rec, note="User rejected", decided_at_ist=""):
        aid = str(approval_id)
        now = utc_now_iso()
        lock_suffix = " FOR UPDATE" if self.supports_for_update else ""

        def _tx(cur):
            self._exec(cur, "SELECT status FROM decisions WHERE approval_id = %s" + lock_suffix, (aid,))
            existing_dec = cur.fetchone()
            if existing_dec:
                raise DatabaseError("Approval ID %s already decided (%s)" % (aid, existing_dec[0]))

            self._exec(
                cur,
                """
                INSERT INTO decisions (approval_id, market, symbol, status, date_local, payload_json, decided_at_utc)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    aid,
                    market,
                    str(decision_rec["symbol"]).upper(),
                    str(decision_rec.get("status", "REJECTED")),
                    str(decision_rec.get("date_ist") or decision_rec.get("date_local") or ""),
                    json.dumps(decision_rec),
                    now,
                ),
            )
            self._exec(cur, "SELECT payload_json FROM approval_tickets WHERE approval_id = %s", (aid,))
            t_row = cur.fetchone()
            if t_row:
                t_doc = json.loads(t_row[0])
                t_doc["status"] = "REJECTED"
                t_doc["decision_note"] = note
                t_doc["decided_at_ist"] = decided_at_ist or now
                self._exec(
                    cur,
                    "UPDATE approval_tickets SET status = %s, payload_json = %s, updated_at_utc = %s WHERE approval_id = %s",
                    ("REJECTED", json.dumps(t_doc), now, aid),
                )
            return True

        return self._run_tx(_tx)

    def has_scan_slot(self, market, slot_key):
        def _tx(cur):
            self._exec(cur, "SELECT 1 FROM scan_slots WHERE market = %s AND slot_key = %s", (market, slot_key))
            return cur.fetchone() is not None

        return self._run_tx(_tx)

    def save_scan_bundle(self, market, scan_record, signals, new_tickets, slot_key=None):
        now = utc_now_iso()
        scan_id = str(scan_record["scan_id"])
        date_local = str(scan_record.get("date_ist") or scan_record.get("date_et") or scan_record.get("date_local") or "")

        def _tx(cur):
            if slot_key:
                self._exec(
                    cur,
                    """
                    INSERT INTO scan_slots (market, slot_key, scan_id, status, created_at_utc)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (market, slot_key) DO NOTHING
                    """,
                    (market, str(slot_key), scan_id, str(scan_record.get("status", "OK")), now),
                )
            self._exec(
                cur,
                """
                INSERT INTO scan_logs (scan_id, market, date_local, status, payload_json, created_at_utc)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (scan_id) DO NOTHING
                """,
                (scan_id, market, date_local, str(scan_record.get("status", "OK")), json.dumps(scan_record), now),
            )
            for idx, sig in enumerate(signals or []):
                s_key = "%s|%s|%s|%s|%s" % (
                    market,
                    scan_id,
                    sig.get("symbol", ""),
                    sig.get("action", ""),
                    sig.get("candle_timestamp") or idx,
                )
                self._exec(
                    cur,
                    """
                    INSERT INTO signals (signal_key, market, symbol, action, candle_timestamp, date_local, payload_json, created_at_utc)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (signal_key) DO NOTHING
                    """,
                    (
                        s_key,
                        market,
                        str(sig.get("symbol", "")).upper(),
                        str(sig.get("action", "NO TRADE")),
                        sig.get("candle_timestamp"),
                        str(sig.get("date_ist") or sig.get("date_et") or date_local),
                        json.dumps(sig),
                        now,
                    ),
                )
            for t in (new_tickets or []):
                aid = str(t["approval_id"])
                self._exec(
                    cur,
                    """
                    INSERT INTO approval_tickets (approval_id, market, symbol, side, status, date_local, notified_telegram, notified_email, payload_json, updated_at_utc)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (approval_id) DO NOTHING
                    """,
                    (
                        aid,
                        market,
                        str(t["symbol"]).upper(),
                        str(t["side"]).upper(),
                        str(t.get("status", "PENDING_APPROVAL")),
                        str(t.get("date_ist") or t.get("date_et") or date_local),
                        1 if t.get("notified_telegram") else 0,
                        1 if t.get("notified_email") else 0,
                        json.dumps(t),
                        now,
                    ),
                )
            return True

        return self._run_tx(_tx)

    def load_scans(self, market, date_local=None):
        def _tx(cur):
            if date_local:
                self._exec(
                    cur,
                    "SELECT payload_json FROM scan_logs WHERE market = %s AND date_local = %s ORDER BY created_at_utc ASC",
                    (market, date_local),
                )
            else:
                self._exec(
                    cur,
                    "SELECT payload_json FROM scan_logs WHERE market = %s ORDER BY created_at_utc ASC",
                    (market,),
                )
            return [json.loads(r[0]) for r in cur.fetchall()]

        return self._run_tx(_tx)

    def load_signals(self, market, date_local=None):
        def _tx(cur):
            if date_local:
                self._exec(
                    cur,
                    "SELECT payload_json FROM signals WHERE market = %s AND date_local = %s ORDER BY created_at_utc ASC",
                    (market, date_local),
                )
            else:
                self._exec(
                    cur,
                    "SELECT payload_json FROM signals WHERE market = %s ORDER BY created_at_utc ASC",
                    (market,),
                )
            return [json.loads(r[0]) for r in cur.fetchall()]

        return self._run_tx(_tx)

    def load_tickets(self, market, status=None, date_local=None):
        def _tx(cur):
            clauses = ["market = %s"]
            params = [market]
            if status:
                clauses.append("status = %s")
                params.append(status)
            if date_local:
                clauses.append("date_local = %s")
                params.append(date_local)
            sql = "SELECT payload_json FROM approval_tickets WHERE " + " AND ".join(clauses) + " ORDER BY updated_at_utc ASC"
            self._exec(cur, sql, tuple(params))
            return [json.loads(r[0]) for r in cur.fetchall()]

        return self._run_tx(_tx)

    def get_ticket(self, approval_id):
        def _tx(cur):
            self._exec(cur, "SELECT market, payload_json FROM approval_tickets WHERE approval_id = %s", (str(approval_id),))
            row = cur.fetchone()
            if not row:
                return None
            doc = json.loads(row[1])
            doc.setdefault("_market", row[0])
            return doc

        return self._run_tx(_tx)

    def mark_ticket_notified(self, approval_id, *, channel, message_id=None, notified_at_ist=""):
        now = utc_now_iso()
        aid = str(approval_id)

        def _tx(cur):
            self._exec(cur, "SELECT payload_json FROM approval_tickets WHERE approval_id = %s", (aid,))
            row = cur.fetchone()
            if not row:
                return False
            t_doc = json.loads(row[0])
            if channel == "telegram":
                t_doc["notified_telegram"] = True
                t_doc["notified_telegram_at_ist"] = notified_at_ist or now
                if message_id is not None:
                    t_doc["telegram_message_id"] = message_id
                self._exec(
                    cur,
                    "UPDATE approval_tickets SET notified_telegram = 1, payload_json = %s, updated_at_utc = %s WHERE approval_id = %s",
                    (json.dumps(t_doc), now, aid),
                )
            elif channel == "email":
                t_doc["notified_email"] = True
                t_doc["notified_email_at_ist"] = notified_at_ist or now
                self._exec(
                    cur,
                    "UPDATE approval_tickets SET notified_email = 1, payload_json = %s, updated_at_utc = %s WHERE approval_id = %s",
                    (json.dumps(t_doc), now, aid),
                )
            return True

        return self._run_tx(_tx)

    def expire_ticket(self, approval_id, reason, decided_at_ist=""):
        now = utc_now_iso()
        aid = str(approval_id)

        def _tx(cur):
            self._exec(cur, "SELECT status, payload_json FROM approval_tickets WHERE approval_id = %s", (aid,))
            row = cur.fetchone()
            if not row or row[0] != "PENDING_APPROVAL":
                return False
            t_doc = json.loads(row[1])
            t_doc["status"] = "EXPIRED"
            t_doc["decision_note"] = reason
            t_doc["decided_at_ist"] = decided_at_ist or now
            self._exec(
                cur,
                "UPDATE approval_tickets SET status = %s, payload_json = %s, updated_at_utc = %s WHERE approval_id = %s",
                ("EXPIRED", json.dumps(t_doc), now, aid),
            )
            return True

        return self._run_tx(_tx)

    def load_decisions(self, market):
        def _tx(cur):
            self._exec(
                cur,
                "SELECT payload_json FROM decisions WHERE market = %s ORDER BY decided_at_utc ASC",
                (market,),
            )
            return [json.loads(r[0]) for r in cur.fetchall()]

        return self._run_tx(_tx)

    def get_runtime_state(self, state_key, default=None):
        def _tx(cur):
            self._exec(cur, "SELECT payload_json FROM runtime_state WHERE state_key = %s", (str(state_key),))
            row = cur.fetchone()
            return json.loads(row[0]) if row else copy.deepcopy(default)

        return self._run_tx(_tx)

    def set_runtime_state(self, state_key, doc):
        now = utc_now_iso()

        def _tx(cur):
            self._exec(
                cur,
                """
                INSERT INTO runtime_state (state_key, payload_json, updated_at_utc)
                VALUES (%s, %s, %s)
                ON CONFLICT (state_key) DO UPDATE SET
                    payload_json = EXCLUDED.payload_json,
                    updated_at_utc = EXCLUDED.updated_at_utc
                """,
                (str(state_key), json.dumps(doc), now),
            )
            return True

        return self._run_tx(_tx)

    def get_notice_channels(self, state_key, notice_key):
        """Return confirmed delivery flags {'telegram': bool, 'email': bool} for `notice_key`."""
        doc = self.get_runtime_state(state_key, default={}) or {}
        if isinstance(doc.get("channels"), dict):
            entry = doc["channels"].get(notice_key)
            if isinstance(entry, dict):
                return {"telegram": bool(entry.get("telegram")), "email": bool(entry.get("email"))}
        if notice_key in (doc.get("keys") or []):
            return {"telegram": True, "email": True}
        return {"telegram": False, "email": False}

    def mark_notice_channel(self, state_key, notice_key, channel, max_entries=200):
        """Atomically record confirmed delivery for a single notification channel."""
        now = utc_now_iso()
        skey = str(state_key)
        nkey = str(notice_key)
        ch = str(channel)
        lock_suffix = " FOR UPDATE" if self.supports_for_update else ""

        def _tx(cur):
            self._exec(cur, "SELECT payload_json FROM runtime_state WHERE state_key = %s" + lock_suffix, (skey,))
            row = cur.fetchone()
            doc = json.loads(row[0]) if row else {}
            if not isinstance(doc, dict):
                doc = {}
            channels = doc.get("channels")
            if not isinstance(channels, dict):
                channels = {}
                # Preserve legacy list entries if present
                for old_k in (doc.get("keys") or []):
                    channels[str(old_k)] = {"telegram": True, "email": True}
            entry = dict(channels.get(nkey) or {})
            entry[ch] = True
            # Move updated key to end and bound retained keys
            channels.pop(nkey, None)
            channels[nkey] = entry
            if len(channels) > int(max_entries):
                excess = len(channels) - int(max_entries)
                for old_k in list(channels.keys())[:excess]:
                    channels.pop(old_k, None)
            doc = {"channels": channels}
            self._exec(
                cur,
                """
                INSERT INTO runtime_state (state_key, payload_json, updated_at_utc)
                VALUES (%s, %s, %s)
                ON CONFLICT (state_key) DO UPDATE SET
                    payload_json = EXCLUDED.payload_json,
                    updated_at_utc = EXCLUDED.updated_at_utc
                """,
                (skey, json.dumps(doc), now),
            )
            return True

        return self._run_tx(_tx)


class PostgresStore(_SqlStoreBase):
    """Neon-compatible PostgreSQL store (accepts DATABASE_URL or injected conn_factory)."""

    backend_name = "neon_postgres"
    placeholder = "%s"
    supports_for_update = True
    is_postgres = True

    def __init__(self, dsn, *, conn_factory=None, connect_retries=1):
        self.dsn = normalize_neon_dsn(dsn)
        self._conn_factory = conn_factory
        self._connect_retries = max(0, int(connect_retries))

    def _connect(self):
        last_exc = None
        for attempt in range(self._connect_retries + 1):
            try:
                if self._conn_factory is not None:
                    return self._conn_factory(self.dsn)
                return _open_postgres_connection(self.dsn)
            except DatabaseError:
                raise
            except Exception as exc:
                last_exc = exc
                if attempt >= self._connect_retries:
                    raise DatabaseError(sanitize_db_error(exc, dsn=self.dsn)) from None
        raise DatabaseError(sanitize_db_error(last_exc, dsn=self.dsn))


class SQLiteStore(_SqlStoreBase):
    """SQLite durable store with identical schema/semantics for local runtime or isolated tests."""

    backend_name = "sqlite"
    placeholder = "?"
    supports_for_update = False
    is_postgres = False

    def __init__(self, db_path):
        self.db_path = str(db_path)

    def _connect(self):
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level="DEFERRED")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn


def build_store_from_env(*, db_url=None, sqlite_path=None):
    """Create PostgresStore if DATABASE_URL is configured, SQLiteStore if sqlite_path is set, else None."""
    url = str(db_url if db_url is not None else os.environ.get("DATABASE_URL", "")).strip()
    if url:
        try:
            store = PostgresStore(url)
            store.ensure_schema()
            return store
        except Exception as exc:
            raise DatabaseError(sanitize_db_error(exc, dsn=url)) from None
    if sqlite_path:
        store = SQLiteStore(sqlite_path)
        store.ensure_schema()
        return store
    return None


def _read_json_if_exists(path):
    p = Path(path)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DatabaseError("Cannot read local JSON %s during migration: %s" % (p, exc)) from exc


def migrate_local_json_to_store(
    store,
    *,
    india_base_dir=None,
    us_base_dir=None,
    root_trader_dir=None
):
    """Safely and idempotently copy existing local India & US JSON records into `store`.

    Guarantees:
    - Never alters or deletes local source JSON files.
    - Never overwrites an already-present portfolio in `store` (`only_if_absent=True`).
    - Preserves all existing trade_history, simulated_orders, signals, tickets, decisions,
      and processed scan slots via ON CONFLICT DO NOTHING semantics.
    """
    store.ensure_schema()
    summary = {"india": {}, "us": {}}

    # 1. India migration
    if india_base_dir is not None:
        ib = Path(india_base_dir)
        ist = ib / "state"
        pf_doc = _read_json_if_exists(ib / "portfolio.json")
        if isinstance(pf_doc, dict):
            inserted_pf = store.save_portfolio("india", pf_doc, only_if_absent=True)
            summary["india"]["portfolio_inserted"] = bool(inserted_pf)
            # Backfill immutable trades table from portfolio trade_history
            for tr in pf_doc.get("trade_history", []):
                if isinstance(tr, dict) and tr.get("trade_id"):
                    _insert_trade_idempotent(store, "india", tr)

        ord_doc = _read_json_if_exists(ib / "simulated_orders.json")
        if isinstance(ord_doc, dict):
            orders = ord_doc.get("orders") or []
            for rec in orders:
                if isinstance(rec, dict) and rec.get("approval_id"):
                    _insert_order_idempotent(store, "india", rec)
            summary["india"]["orders_migrated"] = len(orders)

        scans_doc = _read_json_if_exists(ist / "scans.json")
        if isinstance(scans_doc, dict):
            scans = scans_doc.get("scans") or []
            for sc in scans:
                if isinstance(sc, dict) and sc.get("scan_id"):
                    store.save_scan_bundle("india", sc, [], [], slot_key=sc.get("slot_ist"))
            for slot in scans_doc.get("processed_slots") or []:
                _insert_slot_idempotent(store, "india", str(slot), scan_id="MIGRATED-" + str(slot))
            if scans_doc.get("latest_prices"):
                store.set_runtime_state("india:latest_prices", scans_doc["latest_prices"])
            summary["india"]["scans_migrated"] = len(scans)

        sig_doc = _read_json_if_exists(ist / "signals.json")
        if isinstance(sig_doc, dict):
            sigs = sig_doc.get("signals") or []
            tks = sig_doc.get("tickets") or []
            if sigs or tks:
                synth_scan = {
                    "scan_id": "MIGRATED-INDIA-SIGNALS",
                    "date_ist": (sigs[-1].get("date_ist") if sigs else ""),
                    "status": "OK",
                }
                store.save_scan_bundle("india", synth_scan, sigs, tks, slot_key=None)
            summary["india"]["signals_migrated"] = len(sigs)
            summary["india"]["tickets_migrated"] = len(tks)

        dec_doc = _read_json_if_exists(ist / "decisions.json")
        if isinstance(dec_doc, dict):
            decs = dec_doc.get("decisions") or []
            for d in decs:
                if isinstance(d, dict) and d.get("approval_id"):
                    _insert_decision_idempotent(store, "india", d)
            summary["india"]["decisions_migrated"] = len(decs)

        tg_doc = _read_json_if_exists(ist / "telegram_state.json")
        if isinstance(tg_doc, dict):
            if store.get_runtime_state("india:telegram_state") is None:
                store.set_runtime_state("india:telegram_state", tg_doc)
                summary["india"]["telegram_state_migrated"] = True

    # 2. US migration (reads trader/us/ and optional legacy trader/ files without touching originals)
    if us_base_dir is not None or root_trader_dir is not None:
        ub = Path(us_base_dir) if us_base_dir is not None else None
        rb = Path(root_trader_dir) if root_trader_dir is not None else None

        pf_us = _read_json_if_exists(ub / "portfolio.json") if ub else None
        if pf_us is None and rb is not None:
            pf_us = _read_json_if_exists(rb / "portfolio.json")
        if isinstance(pf_us, dict):
            norm_pf = copy.deepcopy(pf_us)
            norm_pf.setdefault("currency", "USD")
            norm_pf.setdefault("exchange", "NYSE/NASDAQ")
            norm_pf.setdefault("paper", True)
            norm_pf.setdefault("live_enabled", False)
            norm_pf.setdefault("initial_capital", float(norm_pf.get("cash", 0.0)))
            norm_pf.setdefault("positions", [])
            norm_pf.setdefault("daily_risk", {})
            norm_pf.setdefault("trade_history", [])
            inserted = store.save_portfolio("us", norm_pf, only_if_absent=True)
            summary["us"]["portfolio_inserted"] = bool(inserted)
            for tr in norm_pf.get("trade_history", []):
                if isinstance(tr, dict) and tr.get("trade_id"):
                    _insert_trade_idempotent(store, "us", tr)

        ord_us = _read_json_if_exists(ub / "simulated_orders.json") if ub else None
        if isinstance(ord_us, dict):
            for rec in ord_us.get("orders") or []:
                if isinstance(rec, dict) and rec.get("approval_id"):
                    _insert_order_idempotent(store, "us", rec)
            summary["us"]["orders_migrated"] = len(ord_us.get("orders") or [])

        if ub and (ub / "state").exists():
            ust = ub / "state"
            dec_us = _read_json_if_exists(ust / "decisions.json")
            if isinstance(dec_us, dict):
                for d in dec_us.get("decisions") or []:
                    if isinstance(d, dict) and d.get("approval_id"):
                        _insert_decision_idempotent(store, "us", d)

    return summary


def _insert_trade_idempotent(store, market, tr):
    now = utc_now_iso()

    def _tx(cur):
        store._exec(
            cur,
            """
            INSERT INTO trades (trade_id, market, approval_id, symbol, side, qty, price, charges, slippage, date_local, payload_json, created_at_utc)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (trade_id) DO NOTHING
            """,
            (
                str(tr["trade_id"]),
                market,
                tr.get("approval_id"),
                str(tr.get("symbol", "")).upper(),
                str(tr.get("side", "")).upper(),
                int(tr.get("qty", 0)),
                float(tr.get("price", 0.0)),
                float(tr.get("charges_inr", tr.get("charges", 0.0))),
                float(tr.get("slippage_inr", tr.get("slippage", 0.0))),
                str(tr.get("date_ist") or tr.get("date_et") or tr.get("date_local") or ""),
                json.dumps(tr),
                now,
            ),
        )

    store._run_tx(_tx)


def _insert_order_idempotent(store, market, rec):
    now = utc_now_iso()

    def _tx(cur):
        store._exec(
            cur,
            """
            INSERT INTO simulated_orders (approval_id, market, symbol, side, qty, status, payload_json, created_at_utc)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (approval_id) DO NOTHING
            """,
            (
                str(rec["approval_id"]),
                market,
                str(rec.get("symbol", "")).upper(),
                str(rec.get("side", "")).lower(),
                float(rec.get("qty", 0)),
                str(rec.get("status", "SIMULATED")),
                json.dumps(rec),
                str(rec.get("created_at") or now),
            ),
        )

    store._run_tx(_tx)


def _insert_slot_idempotent(store, market, slot_key, *, scan_id):
    now = utc_now_iso()

    def _tx(cur):
        store._exec(
            cur,
            """
            INSERT INTO scan_slots (market, slot_key, scan_id, status, created_at_utc)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (market, slot_key) DO NOTHING
            """,
            (market, slot_key, scan_id, "MIGRATED", now),
        )

    store._run_tx(_tx)


def _insert_decision_idempotent(store, market, d):
    now = utc_now_iso()

    def _tx(cur):
        store._exec(
            cur,
            """
            INSERT INTO decisions (approval_id, market, symbol, status, date_local, payload_json, decided_at_utc)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (approval_id) DO NOTHING
            """,
            (
                str(d["approval_id"]),
                market,
                str(d.get("symbol", "")).upper(),
                str(d.get("status", "")),
                str(d.get("date_ist") or d.get("date_et") or d.get("date_local") or ""),
                json.dumps(d),
                now,
            ),
        )

    store._run_tx(_tx)
