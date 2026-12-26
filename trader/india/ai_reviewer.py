"""Optional, strictly advisory AI reviewer for NSE 1-hour trade setups.

Safety guarantees:
- Disabled unless `ai_review.enabled` is true (or AI_REVIEW_ENABLED=true) AND
  a valid GEMINI_API_KEY or OPENAI_API_KEY is present in environment variables.
- Never alters entry, stop_loss, target, quantity, action, or risk_status.
- Never generates trades from NO TRADE signals and never approves/executes orders.
- Never logs API keys; falls back cleanly to deterministic technical reason on errors.
"""

import json
import os
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0; +https://github.com/Jakeschincariol/day-trader-skill)"
ALLOWED_CAUTION = ("LOW", "MEDIUM", "HIGH")


def is_ai_enabled(cfg):
    """True only when explicitly enabled AND a provider API key exists in env."""
    ai_cfg = (cfg or {}).get("ai_review") or {}
    env_flag = os.environ.get("AI_REVIEW_ENABLED", "").strip().lower() in ("1", "true", "yes")
    enabled = bool(ai_cfg.get("enabled", False)) or env_flag
    if not enabled:
        return False, "disabled"
    provider = str(ai_cfg.get("provider") or os.environ.get("AI_PROVIDER") or "gemini").strip().lower()
    if provider == "openai":
        key = os.environ.get("OPENAI_API_KEY", "").strip()
        return (True, "openai") if key else (False, "missing OPENAI_API_KEY")
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    return (True, "gemini") if key else (False, "missing GEMINI_API_KEY")


def fetch_symbol_headlines(symbol, *, limit=4, timeout=5, urlopen_fn=None):
    """Best-effort fetch of public Yahoo RSS headlines for SYMBOL.NS; never fails scanning."""
    opener = urlopen_fn or urllib.request.urlopen
    url = "https://feeds.finance.yahoo.com/rss/2.0/headline?s=%s.NS&region=IN&lang=en-IN" % str(symbol).upper()
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with opener(req, timeout=timeout) as resp:
            xml_text = resp.read().decode("utf-8", "replace")
        root = ET.fromstring(xml_text)
        titles = []
        for item in root.findall(".//item/title"):
            if item.text and item.text.strip():
                titles.append(item.text.strip())
            if len(titles) >= limit:
                break
        return titles
    except Exception:
        return []


def _build_prompt(signal, headlines):
    payload = {
        "symbol": signal.get("symbol"),
        "exchange": "NSE",
        "action": signal.get("action"),
        "timeframe": signal.get("timeframe", "1h"),
        "candle_timestamp": signal.get("candle_timestamp"),
        "entry": signal.get("entry"),
        "stop_loss": signal.get("stop_loss"),
        "target": signal.get("target"),
        "quantity": signal.get("quantity"),
        "planned_risk_inr": signal.get("planned_risk_inr"),
        "risk_reward_ratio": signal.get("risk_reward_ratio"),
        "indicators": signal.get("indicators") or {},
        "technical_reason": signal.get("reason", ""),
        "recent_headlines": list(headlines or []),
    }
    return (
        "You are an advisory risk reviewer for an automated India NSE cash-equity paper-trading scanner.\n"
        "You MUST NOT suggest changing entry, stop_loss, target, quantity, or placing real orders.\n"
        "Return ONLY valid JSON with these exact keys:\n"
        "- plain_english_summary: string (1-2 sentences explaining the technical setup simply)\n"
        "- event_risks: string (potential earnings/news/corporate-action risks from headlines or 'None observed')\n"
        "- market_condition_notes: string (notable volatility, RSI, or trend observations)\n"
        "- caution_level: 'LOW' | 'MEDIUM' | 'HIGH'\n"
        "- caution_note: string (concise pre-approval caution for a human trader)\n\n"
        "Setup JSON:\n%s" % json.dumps(payload, indent=2)
    )


def _parse_ai_json(raw_text, fallback_reason):
    text = (raw_text or "").strip()
    if text.startswith("```"):
        lines = [ln for ln in text.splitlines() if not ln.strip().startswith("```")]
        text = "\n".join(lines).strip()
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("AI output is not a JSON object")
    caution = str(data.get("caution_level", "MEDIUM")).strip().upper()
    if caution not in ALLOWED_CAUTION:
        caution = "MEDIUM"
    return {
        "plain_english_summary": str(data.get("plain_english_summary") or fallback_reason)[:400],
        "event_risks": str(data.get("event_risks") or "Unverified; check NSE announcements.")[:250],
        "market_condition_notes": str(data.get("market_condition_notes") or "Standard 1h session.")[:250],
        "caution_level": caution,
        "caution_note": str(data.get("caution_note") or "Verify chart and news before approving.")[:250],
    }


def _call_gemini(prompt, model, api_key, timeout, urlopen_fn):
    url = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent" % model
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )
    with urlopen_fn(req, timeout=timeout) as resp:
        doc = json.loads(resp.read().decode("utf-8", "replace"))
    candidates = doc.get("candidates") or []
    parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
    return parts[0].get("text", "") if parts else ""


def _call_openai(prompt, model, api_key, timeout, urlopen_fn):
    url = "https://api.openai.com/v1/chat/completions"
    body = json.dumps({
        "model": model,
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": "Respond with valid JSON only."},
            {"role": "user", "content": prompt},
        ],
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + api_key,
        },
        method="POST",
    )
    with urlopen_fn(req, timeout=timeout) as resp:
        doc = json.loads(resp.read().decode("utf-8", "replace"))
    choices = doc.get("choices") or []
    return ((choices[0].get("message") or {}).get("content") or "") if choices else ""


def review_signal(signal, cfg, *, headlines=None, urlopen_fn=None):
    """Return read-only advisory AI review dict; never modifies trade parameters."""
    if not isinstance(signal, dict) or signal.get("action") not in ("BUY", "SELL"):
        return {"status": "SKIPPED", "reason": "Non-actionable signal"}
    if signal.get("risk_status") != "PASS":
        return {"status": "SKIPPED", "reason": "Risk check did not pass"}

    enabled, detail = is_ai_enabled(cfg)
    fallback_reason = str(signal.get("reason") or "Deterministic 1h technical setup")
    if not enabled:
        return {
            "status": "DISABLED",
            "provider": None,
            "model": None,
            "plain_english_summary": fallback_reason,
            "event_risks": "AI advisory disabled (%s)." % detail,
            "market_condition_notes": "",
            "caution_level": "MEDIUM",
            "caution_note": "Manual review required before approval.",
        }

    ai_cfg = (cfg or {}).get("ai_review") or {}
    provider = detail
    timeout = float(ai_cfg.get("timeout_seconds", 10))
    opener = urlopen_fn or urllib.request.urlopen
    default_model = "gpt-4o-mini" if provider == "openai" else "gemini-2.5-flash"
    model = str(ai_cfg.get("model") or os.environ.get("AI_MODEL") or default_model).strip()

    if headlines is None:
        headlines = fetch_symbol_headlines(signal["symbol"], timeout=min(timeout, 4.0), urlopen_fn=opener)

    prompt = _build_prompt(signal, headlines)
    try:
        if provider == "openai":
            key = os.environ.get("OPENAI_API_KEY", "").strip()
            raw = _call_openai(prompt, model, key, timeout, opener)
        else:
            key = os.environ.get("GEMINI_API_KEY", "").strip()
            raw = _call_gemini(prompt, model, key, timeout, opener)
        parsed = _parse_ai_json(raw, fallback_reason)
        parsed.update({
            "status": "OK",
            "provider": provider,
            "model": model,
            "headlines_count": len(headlines or []),
        })
        return parsed
    except Exception as exc:
        # Never expose keys or halt scanning on AI failure
        return {
            "status": "FALLBACK",
            "provider": provider,
            "model": model,
            "plain_english_summary": fallback_reason,
            "event_risks": "AI advisory unavailable (%s); verify NSE news manually." % type(exc).__name__,
            "market_condition_notes": "",
            "caution_level": "MEDIUM",
            "caution_note": "Deterministic setup only; AI reviewer fell back safely.",
        }
