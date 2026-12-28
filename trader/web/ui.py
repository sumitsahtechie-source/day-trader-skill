"""Mobile-friendly dark-mode HTML dashboard for dual-market paper trading."""

import html


def _esc(val):
    return html.escape(str(val if val is not None else ""))


def render_login_html(error=""):
    err_block = '<div class="alert error">%s</div>' % _esc(error) if error else ""
    return """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Dual-Market Paper Trader Sign In</title>
<style>
body{font-family:system-ui,-apple-system,sans-serif;background:#0d1117;color:#e6edf3;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:16px}
.card{background:#161b22;border:1px solid #30363d;border-radius:12px;padding:24px;max-width:380px;width:100%%}
h1{font-size:1.15rem;margin:0 0 8px} .sub{color:#8b949e;font-size:.85rem;margin-bottom:16px}
input{width:100%%;box-sizing:border-box;padding:10px;border-radius:8px;border:1px solid #30363d;background:#0d1117;color:#e6edf3;margin-bottom:12px}
button{width:100%%;padding:10px;border:0;border-radius:8px;background:#238636;color:#fff;font-weight:600;cursor:pointer}
.error{background:#490202;border:1px solid #f85149;color:#ffa198;padding:8px;border-radius:8px;margin-bottom:12px;font-size:.85rem}
</style></head><body><div class="card">
<h1>Dual-Market Paper Trader</h1>
<div class="sub">PAPER / SIMULATED ONLY | Live trading permanently disabled</div>
%s
<form method="post" action="/login">
<input type="password" name="password" placeholder="Dashboard Password" required autofocus>
<button type="submit">Sign In</button>
</form></div></body></html>""" % err_block


def render_dashboard_html(snapshot, *, message=""):
    ind = snapshot["india"]
    us = snapshot["us"]
    isum = ind["summary"]
    usum = us["summary"]
    msg_html = '<div class="banner">%s</div>' % _esc(message) if message else ""

    def _ticket_cards(market, tickets, ccy):
        if not tickets:
            return '<div class="muted">No pending approval tickets.</div>'
        rows = []
        for t in tickets:
            aid = _esc(t["approval_id"])
            rows.append(
                '<div class="ticket">'
                '<div><strong>%s %d %s</strong> @ %s %.2f <span class="badge">%s</span></div>'
                '<div class="muted small">SL %.2f | Target %.2f | ID: %s</div>'
                '<div class="muted small">%s</div>'
                '<div class="actions">'
                '<form method="post" action="/ui/decide" onsubmit="return confirm(\'Confirm simulated PAPER %s for %s?\')">'
                '<input type="hidden" name="approval_id" value="%s"><input type="hidden" name="decision" value="YES">'
                '<button class="btn yes" type="submit">APPROVE YES (PAPER)</button></form>'
                '<form method="post" action="/ui/decide">'
                '<input type="hidden" name="approval_id" value="%s"><input type="hidden" name="decision" value="NO">'
                '<button class="btn no" type="submit">REJECT NO</button></form>'
                '</div></div>'
                % (
                    _esc(t["side"]), int(t["quantity"]), _esc(t["symbol"]), _esc(ccy), float(t["entry"]), _esc(market.upper()),
                    float(t.get("stop_loss") or 0.0), float(t.get("target") or 0.0), aid,
                    _esc(t.get("reason", "")),
                    _esc(t["side"]), _esc(t["symbol"]), aid, aid,
                )
            )
        return "".join(rows)

    def _history_rows(trades, ccy):
        if not trades:
            return '<tr><td colspan="5" class="muted">No simulated trades yet.</td></tr>'
        out = []
        for tr in reversed(trades):
            out.append(
                "<tr><td>%s</td><td>%s %s</td><td>%d</td><td>%s %.2f</td><td>%s</td></tr>"
                % (
                    _esc(tr.get("trade_id", "")),
                    _esc(tr.get("side", "")),
                    _esc(tr.get("symbol", "")),
                    int(tr.get("qty", 0)),
                    _esc(ccy),
                    float(tr.get("price", 0.0)),
                    _esc(tr.get("status", "PAPER / SIMULATED")),
                )
            )
        return "".join(out)

    def _data_status_box(mkt):
        ds = mkt.get("data_status") or {}
        prov = _esc(ds.get("provider") or "unknown")
        st = _esc(ds.get("status") or "NO_SCAN_YET")
        delayed_lbl = "DELAYED FEED" if ds.get("delayed") else "OFFLINE / TEST"
        last_ts = _esc(ds.get("last_scan_at") or "None")
        note = _esc(ds.get("feed_note") or "")
        errs = int(ds.get("error_count") or 0)
        return (
            '<div class="feed-meta">'
            '<span>Data: <strong>%s</strong> <span class="badge">%s</span> <span class="badge">%s</span></span>'
            '<div class="muted small">Last scan: %s | Errors: %d</div>'
            '<div class="muted small">%s</div>'
            '</div>'
            % (prov, st, delayed_lbl, last_ts, errs, note)
        )

    def _signals_rows(signals, ccy):
        if not signals:
            return '<tr><td colspan="5" class="muted">No signals scanned today.</td></tr>'
        out = []
        for s in reversed(signals):
            fresh = (s.get("data_freshness") or {}).get("status", "?")
            entry = ("%s %.2f" % (_esc(ccy), float(s["entry"]))) if s.get("entry") is not None else "-"
            out.append(
                "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>"
                % (
                    _esc(s.get("symbol", "")),
                    _esc(s.get("action", "NO TRADE")),
                    entry,
                    _esc(fresh),
                    _esc(s.get("risk_status", "N/A")),
                )
            )
        return "".join(out)

    def _scans_rows(scans, ts_key):
        if not scans:
            return '<tr><td colspan="4" class="muted">No scans recorded yet.</td></tr>'
        out = []
        for sc in reversed(scans):
            out.append(
                "<tr><td>%s</td><td>%s</td><td>%s (%s)</td><td>%d</td></tr>"
                % (
                    _esc(sc.get("scan_id", "")),
                    _esc(sc.get(ts_key, "")),
                    _esc(sc.get("status", "")),
                    _esc(sc.get("provider", "-")),
                    len(sc.get("errors") or []),
                )
            )
        return "".join(out)

    return """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Dual-Market Paper Trading Dashboard</title>
<style>
body{font-family:system-ui,-apple-system,sans-serif;background:#0d1117;color:#e6edf3;margin:0;padding:16px}
.wrap{max-width:1040px;margin:0 auto}
.topbar{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;padding:12px 16px;background:#161b22;border:1px solid #30363d;border-radius:12px;margin-bottom:16px}
.topbar-right{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
.pill{background:#1f6feb22;border:1px solid #1f6feb;color:#79c0ff;padding:4px 10px;border-radius:999px;font-size:.78rem;font-weight:600}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px;margin-bottom:16px}
.card{background:#161b22;border:1px solid #30363d;border-radius:12px;padding:16px}
h2{font-size:1.05rem;margin:0 0 8px} h3{font-size:.95rem;margin:14px 0 8px}
.stat{display:flex;justify-content:space-between;padding:4px 0;border-bottom:1px solid #21262d;font-size:.9rem}
.actions{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}
.btn{padding:8px 12px;border:0;border-radius:8px;color:#fff;font-weight:600;cursor:pointer;font-size:.85rem}
.scan{background:#1f6feb} .yes{background:#238636} .no{background:#da3633} .pause{background:#6e7681}
.ticket,.feed-meta{background:#0d1117;border:1px solid #30363d;border-radius:8px;padding:10px;margin:8px 0}
.muted{color:#8b949e} .small{font-size:.78rem} .badge{background:#30363d;padding:2px 6px;border-radius:4px;font-size:.72rem}
.banner{background:#12261e;border:1px solid #238636;color:#7ee787;padding:10px 14px;border-radius:8px;margin-bottom:14px}
.tbl-wrap{overflow-x:auto}
table{width:100%%;border-collapse:collapse;font-size:.83rem} th,td{text-align:left;padding:6px;border-bottom:1px solid #21262d}
</style></head><body><div class="wrap">
<div class="topbar">
  <div><strong>Dual-Market Paper Trader</strong><div class="muted small">Store: %s | Updated: %s</div></div>
  <div class="topbar-right">
    <div class="pill">PAPER / SIMULATED ONLY (LIVE DISABLED)</div>
    <form method="post" action="/logout"><button class="btn pause" type="submit">Sign Out</button></form>
  </div>
</div>
%s
<div class="grid">
  <div class="card">
    <h2>India NSE (INR)</h2>
    <div class="muted small">%s | %s | Paused=%s</div>
    %s
    <div class="stat"><span>Initial Capital</span><span>INR %.2f</span></div>
    <div class="stat"><span>Available Cash</span><span>INR %.2f</span></div>
    <div class="stat"><span>Total Equity</span><span>INR %.2f</span></div>
    <div class="stat"><span>Net Realized / Charges</span><span>INR %+.2f / %.2f</span></div>
    <div class="stat"><span>Daily Risk Used</span><span>INR %.2f / %.2f</span></div>
    <div class="actions">
      <form method="post" action="/ui/scan"><input type="hidden" name="market" value="india"><button class="btn scan" type="submit">Manual Scan India</button></form>
      <form method="post" action="/ui/pause"><input type="hidden" name="market" value="india"><input type="hidden" name="paused" value="%s"><button class="btn pause" type="submit">%s India</button></form>
    </div>
    <h3>Pending India Tickets</h3>
    %s
    <h3>Today's India Signals</h3>
    <div class="tbl-wrap"><table><tr><th>Symbol</th><th>Action</th><th>Entry</th><th>Data</th><th>Risk</th></tr>%s</table></div>
    <h3>Recent India Scans</h3>
    <div class="tbl-wrap"><table><tr><th>Scan</th><th>Time (IST)</th><th>Status</th><th>Err</th></tr>%s</table></div>
  </div>
  <div class="card">
    <h2>US Equities (USD)</h2>
    <div class="muted small">%s | %s | Paused=%s</div>
    %s
    <div class="stat"><span>Initial Capital</span><span>USD %.2f</span></div>
    <div class="stat"><span>Available Cash</span><span>USD %.2f</span></div>
    <div class="stat"><span>Total Equity</span><span>USD %.2f</span></div>
    <div class="stat"><span>Realized / Unrealized</span><span>USD %+.2f / %+.2f</span></div>
    <div class="stat"><span>Daily Risk Used</span><span>USD %.2f / %.2f</span></div>
    <div class="actions">
      <form method="post" action="/ui/scan"><input type="hidden" name="market" value="us"><button class="btn scan" type="submit">Manual Scan US</button></form>
      <form method="post" action="/ui/pause"><input type="hidden" name="market" value="us"><input type="hidden" name="paused" value="%s"><button class="btn pause" type="submit">%s US</button></form>
    </div>
    <h3>Pending US Tickets</h3>
    %s
    <h3>Today's US Signals</h3>
    <div class="tbl-wrap"><table><tr><th>Symbol</th><th>Action</th><th>Entry</th><th>Data</th><th>Risk</th></tr>%s</table></div>
    <h3>Recent US Scans</h3>
    <div class="tbl-wrap"><table><tr><th>Scan</th><th>Time (ET)</th><th>Status</th><th>Err</th></tr>%s</table></div>
  </div>
</div>
<div class="grid">
  <div class="card"><h3>India Trade History (Simulated)</h3><div class="tbl-wrap"><table><tr><th>ID</th><th>Order</th><th>Qty</th><th>Price</th><th>Status</th></tr>%s</table></div></div>
  <div class="card"><h3>US Trade History (Simulated)</h3><div class="tbl-wrap"><table><tr><th>ID</th><th>Order</th><th>Qty</th><th>Price</th><th>Status</th></tr>%s</table></div></div>
</div>
</div></body></html>""" % (
        _esc(snapshot["storage_backend"]),
        _esc(snapshot["generated_at_utc"]),
        msg_html,
        _esc(ind["clock_ist"]), _esc(ind["market_status"]), _esc(ind["paused"]),
        _data_status_box(ind),
        isum["initial_capital"], isum["cash"], isum["total_equity"], isum["net_realized_pnl"], isum["total_charges_inr"],
        isum["daily_risk_used_inr"], isum["daily_risk_limit_inr"],
        "false" if ind["paused"] else "true", "Resume" if ind["paused"] else "Pause",
        _ticket_cards("india", ind["pending_tickets"], "INR"),
        _signals_rows(ind.get("recent_signals", []), "INR"),
        _scans_rows(ind.get("recent_scans", []), "timestamp_ist"),
        _esc(us["clock_et"]), _esc(us["market_status"]), _esc(us["paused"]),
        _data_status_box(us),
        usum["initial_capital"], usum["cash"], usum["total_equity"], usum["realized_pnl"], usum["unrealized_pnl"],
        usum["daily_risk_used_usd"], usum["daily_risk_limit_usd"],
        "false" if us["paused"] else "true", "Resume" if us["paused"] else "Pause",
        _ticket_cards("us", us["pending_tickets"], "USD"),
        _signals_rows(us.get("recent_signals", []), "USD"),
        _scans_rows(us.get("recent_scans", []), "timestamp_et"),
        _history_rows(ind["trade_history"], "INR"),
        _history_rows(us["trade_history"], "USD"),
    )
