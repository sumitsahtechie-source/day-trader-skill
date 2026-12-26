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

    return """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Dual-Market Paper Trading Dashboard</title>
<style>
body{font-family:system-ui,-apple-system,sans-serif;background:#0d1117;color:#e6edf3;margin:0;padding:16px}
.wrap{max-width:1040px;margin:0 auto}
.topbar{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;padding:12px 16px;background:#161b22;border:1px solid #30363d;border-radius:12px;margin-bottom:16px}
.pill{background:#1f6feb22;border:1px solid #1f6feb;color:#79c0ff;padding:4px 10px;border-radius:999px;font-size:.78rem;font-weight:600}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px;margin-bottom:16px}
.card{background:#161b22;border:1px solid #30363d;border-radius:12px;padding:16px}
h2{font-size:1.05rem;margin:0 0 8px} h3{font-size:.95rem;margin:14px 0 8px}
.stat{display:flex;justify-content:space-between;padding:4px 0;border-bottom:1px solid #21262d;font-size:.9rem}
.actions{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}
.btn{padding:8px 12px;border:0;border-radius:8px;color:#fff;font-weight:600;cursor:pointer;font-size:.85rem}
.scan{background:#1f6feb} .yes{background:#238636} .no{background:#da3633} .pause{background:#6e7681}
.ticket{background:#0d1117;border:1px solid #30363d;border-radius:8px;padding:10px;margin-bottom:8px}
.muted{color:#8b949e} .small{font-size:.78rem} .badge{background:#30363d;padding:2px 6px;border-radius:4px;font-size:.72rem}
.banner{background:#12261e;border:1px solid #238636;color:#7ee787;padding:10px 14px;border-radius:8px;margin-bottom:14px}
table{width:100%%;border-collapse:collapse;font-size:.83rem} th,td{text-align:left;padding:6px;border-bottom:1px solid #21262d}
</style></head><body><div class="wrap">
<div class="topbar">
  <div><strong>Dual-Market Paper Trader</strong><div class="muted small">Store: %s | Updated: %s</div></div>
  <div class="pill">PAPER / SIMULATED ONLY (LIVE DISABLED)</div>
</div>
%s
<div class="grid">
  <div class="card">
    <h2>India NSE (INR)</h2>
    <div class="muted small">%s | %s | Paused=%s</div>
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
  </div>
  <div class="card">
    <h2>US Equities (USD)</h2>
    <div class="muted small">%s | %s | Paused=%s</div>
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
  </div>
</div>
<div class="grid">
  <div class="card"><h3>India Trade History (Simulated)</h3><table><tr><th>ID</th><th>Order</th><th>Qty</th><th>Price</th><th>Status</th></tr>%s</table></div>
  <div class="card"><h3>US Trade History (Simulated)</h3><table><tr><th>ID</th><th>Order</th><th>Qty</th><th>Price</th><th>Status</th></tr>%s</table></div>
</div>
</div></body></html>""" % (
        _esc(snapshot["storage_backend"]),
        _esc(snapshot["generated_at_utc"]),
        msg_html,
        _esc(ind["clock_ist"]), _esc(ind["market_status"]), _esc(ind["paused"]),
        isum["initial_capital"], isum["cash"], isum["total_equity"], isum["net_realized_pnl"], isum["total_charges_inr"],
        isum["daily_risk_used_inr"], isum["daily_risk_limit_inr"],
        "false" if ind["paused"] else "true", "Resume" if ind["paused"] else "Pause",
        _ticket_cards("india", ind["pending_tickets"], "INR"),
        _esc(us["clock_et"]), _esc(us["market_status"]), _esc(us["paused"]),
        usum["initial_capital"], usum["cash"], usum["total_equity"], usum["realized_pnl"], usum["unrealized_pnl"],
        usum["daily_risk_used_usd"], usum["daily_risk_limit_usd"],
        "false" if us["paused"] else "true", "Resume" if us["paused"] else "Pause",
        _ticket_cards("us", us["pending_tickets"], "USD"),
        _history_rows(ind["trade_history"], "INR"),
        _history_rows(us["trade_history"], "USD"),
    )
