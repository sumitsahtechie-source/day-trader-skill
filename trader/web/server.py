"""Non-blocking HTTP server binding 0.0.0.0:$PORT for Render & local web UI."""

import hashlib
import hmac
import json
import os
import secrets
import urllib.parse
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from trader.common.database import sanitize_db_error
from trader.web.ui import render_dashboard_html, render_login_html


class WebAuthConfig(object):
    """Dashboard session & cron auth configuration sourced strictly from env vars."""

    def __init__(self, *, dashboard_password=None, session_secret=None, cron_secret=None, allow_open_local=False):
        self.dashboard_password = (
            dashboard_password if dashboard_password is not None else os.environ.get("DASHBOARD_PASSWORD", "").strip()
        )
        self.dashboard_token = os.environ.get("DASHBOARD_TOKEN", "").strip()
        self.session_secret = (
            session_secret if session_secret is not None else os.environ.get("SESSION_SECRET", "").strip()
        ) or (self.dashboard_password or secrets.token_hex(32))
        self.cron_secret = cron_secret if cron_secret is not None else os.environ.get("CRON_SECRET", "").strip()
        is_render = os.environ.get("RENDER", "").strip().lower() in ("1", "true", "yes")
        self.allow_open_local = False if is_render else (
            allow_open_local or (os.environ.get("ALLOW_INSECURE_LOCAL", "").strip().lower() in ("1", "true", "yes"))
        )

    def sign_session(self, user="trader"):
        mac = hmac.new(self.session_secret.encode("utf-8"), user.encode("utf-8"), hashlib.sha256).hexdigest()
        return "%s.%s" % (user, mac)

    def verify_session(self, token):
        if not token or "." not in token:
            return False
        user, sig = token.split(".", 1)
        expected = self.sign_session(user)
        return hmac.compare_digest(token, expected)

    def is_authenticated(self, headers):
        if self.allow_open_local and not (self.dashboard_password or self.dashboard_token):
            return True
        auth = str(headers.get("Authorization") or "").strip()
        x_tok = str(headers.get("X-Dashboard-Token") or "").strip()
        if self.dashboard_token:
            if auth == "Bearer " + self.dashboard_token or hmac.compare_digest(x_tok, self.dashboard_token):
                return True
        if self.dashboard_password and auth == "Bearer " + self.dashboard_password:
            return True
        raw_cookie = headers.get("Cookie")
        if raw_cookie:
            jar = cookies.SimpleCookie()
            try:
                jar.load(raw_cookie)
                if "dts_session" in jar and self.verify_session(jar["dts_session"].value):
                    return True
            except cookies.CookieError:
                pass
        return False

    def is_cron_authorized(self, headers):
        if not self.cron_secret:
            return False
        auth = str(headers.get("Authorization") or "").strip()
        x_cron = str(headers.get("X-Cron-Secret") or "").strip()
        return hmac.compare_digest(x_cron, self.cron_secret) or hmac.compare_digest(auth, "Bearer " + self.cron_secret)


def make_handler(service, auth_cfg):
    """Build HTTP request handler bound to `service` and `auth_cfg`."""

    class DualMarketHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            # Suppress noisy raw request logs; never log tokens/secrets.
            pass

        def _send_json(self, code, payload):
            raw = json.dumps(payload, indent=2).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, code, body, extra_headers=None):
            raw = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _redirect(self, location, extra_headers=None):
            self.send_response(303)
            self.send_header("Location", location)
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()

        def _read_body(self, max_bytes=1048576):
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > max_bytes:
                return b""
            return self.rfile.read(length)

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if path == "/healthz":
                db_ok = {"ok": True, "backend": "local_json"}
                if service.store is not None:
                    try:
                        db_ok = service.store.healthcheck()
                    except Exception as exc:
                        return self._send_json(
                            503,
                            {"ok": False, "paper": True, "live_enabled": False, "error": sanitize_db_error(exc)},
                        )
                return self._send_json(200, {
                    "ok": True,
                    "paper": True,
                    "live_enabled": False,
                    "markets": ["india", "us"],
                    "storage": db_ok,
                })

            if path == "/login":
                return self._send_html(200, render_login_html())

            if not auth_cfg.is_authenticated(self.headers):
                if path.startswith("/api/"):
                    return self._send_json(401, {"error": "Unauthorized"})
                return self._redirect("/login")

            if path == "/api/dashboard":
                return self._send_json(200, service.dashboard_snapshot())

            if path == "/":
                qs = urllib.parse.parse_qs(parsed.query)
                msg = (qs.get("msg") or [""])[0]
                return self._send_html(200, render_dashboard_html(service.dashboard_snapshot(), message=msg))

            return self._send_json(404, {"error": "Not found"})

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            raw_body = self._read_body()

            if path == "/login":
                form = urllib.parse.parse_qs(raw_body.decode("utf-8", "replace"))
                pw = (form.get("password") or [""])[0]
                expected = auth_cfg.dashboard_password or auth_cfg.dashboard_token
                if expected and hmac.compare_digest(pw, expected):
                    is_https = (
                        str(self.headers.get("X-Forwarded-Proto") or "").lower() == "https"
                        or os.environ.get("RENDER", "").strip().lower() in ("1", "true", "yes")
                    )
                    sec_attr = "; Secure" if is_https else ""
                    cookie = "dts_session=%s; Path=/; HttpOnly; SameSite=Lax%s" % (auth_cfg.sign_session("trader"), sec_attr)
                    return self._redirect("/", extra_headers={"Set-Cookie": cookie})
                return self._send_html(401, render_login_html("Invalid password."))

            if path == "/logout":
                is_https = (
                    str(self.headers.get("X-Forwarded-Proto") or "").lower() == "https"
                    or os.environ.get("RENDER", "").strip().lower() in ("1", "true", "yes")
                )
                sec_attr = "; Secure" if is_https else ""
                expired_cookie = (
                    "dts_session=; Path=/; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT; "
                    "HttpOnly; SameSite=Lax%s" % sec_attr
                )
                return self._redirect("/login", extra_headers={"Set-Cookie": expired_cookie})

            if path == "/telegram/webhook":
                try:
                    update = json.loads(raw_body.decode("utf-8") or "{}")
                except ValueError:
                    return self._send_json(400, {"error": "Invalid JSON"})
                sec_hdr = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
                res = service.handle_telegram_webhook(update, secret_header=sec_hdr)
                code = 403 if "unauthorized" in str(res.get("status", "")) else 200
                return self._send_json(code, res)

            if path == "/api/cron/scan":
                if not auth_cfg.is_cron_authorized(self.headers):
                    return self._send_json(401, {"error": "Unauthorized cron trigger"})
                res = service.cron_tick()
                return self._send_json(200, res)

            if not auth_cfg.is_authenticated(self.headers):
                return self._send_json(401, {"error": "Unauthorized"})

            if path in ("/api/scan/india", "/api/scan/us"):
                market = path.rsplit("/", 1)[-1]
                body = json.loads(raw_body.decode("utf-8") or "{}") if raw_body else {}
                res = service.manual_scan(
                    market,
                    allow_closed=bool(body.get("allow_closed", True)),
                    notify=bool(body.get("notify", True)),
                )
                return self._send_json(200, res)

            if path in ("/api/approve", "/api/reject"):
                body = json.loads(raw_body.decode("utf-8") or "{}")
                aid = str(body.get("approval_id") or "").strip()
                dec = "YES" if path.endswith("/approve") else "NO"
                res = service.decide_ticket(aid, dec, source="API")
                code = 200 if res["status"] in ("APPROVED_SIMULATED", "REJECTED") else 400
                return self._send_json(code, res)

            if path in ("/api/pause", "/api/resume"):
                body = json.loads(raw_body.decode("utf-8") or "{}") if raw_body else {}
                market = str(body.get("market") or "all").lower()
                return self._send_json(200, service.set_paused(market, path.endswith("/pause")))

            if path == "/ui/scan":
                form = urllib.parse.parse_qs(raw_body.decode("utf-8", "replace"))
                market = (form.get("market") or ["india"])[0]
                res = service.manual_scan(market, allow_closed=True, notify=True)
                return self._redirect("/?msg=%s" % urllib.parse.quote("Scan %s: %s" % (market.upper(), res.get("status"))))

            if path == "/ui/decide":
                form = urllib.parse.parse_qs(raw_body.decode("utf-8", "replace"))
                aid = (form.get("approval_id") or [""])[0]
                dec = (form.get("decision") or [""])[0]
                res = service.decide_ticket(aid, dec, source="Web dashboard")
                return self._redirect("/?msg=%s" % urllib.parse.quote("Ticket %s: %s" % (aid, res.get("status"))))

            if path == "/ui/pause":
                form = urllib.parse.parse_qs(raw_body.decode("utf-8", "replace"))
                market = (form.get("market") or ["all"])[0]
                paused = (form.get("paused") or ["true"])[0].lower() == "true"
                res = service.set_paused(market, paused)
                return self._redirect("/?msg=%s" % urllib.parse.quote("%s paused=%s" % (market.upper(), res["paused"])))

            return self._send_json(404, {"error": "Not found"})

    return DualMarketHandler


def create_http_server(service, auth_cfg=None, *, host="0.0.0.0", port=None):
    """Instantiate non-blocking ThreadingHTTPServer bound to host:$PORT."""
    bind_port = int(port if port is not None else os.environ.get("PORT", "8000"))
    cfg = auth_cfg or WebAuthConfig()
    return ThreadingHTTPServer((host, bind_port), make_handler(service, cfg))
