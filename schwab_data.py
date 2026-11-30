"""Schwab market data for this app (read-only, standard library only).

Turned on by four secrets (Streamlit Cloud > App settings > Secrets, or GitHub Actions secrets, or env vars):
    SCHWAB_APP_KEY, SCHWAB_APP_SECRET, SCHWAB_REFRESH_TOKEN   (SCHWAB_CALLBACK_URL not needed here)
Get SCHWAB_REFRESH_TOKEN by running `python -m desk.auth` in the confluence-desk repo and copying it
from tokens.json. It expires every 7 days, so paste a fresh one weekly.

If the secrets are missing or Schwab fails, `enabled()` is False / calls raise, and the app
falls back to its old Yahoo data, so nothing breaks.
Endpoints: https://api.schwabapi.com/v1/oauth/token and .../marketdata/v1/{pricehistory,chains}
"""
from __future__ import annotations

import base64
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN_URL = "https://api.schwabapi.com/v1/oauth/token"
MARKET_URL = "https://api.schwabapi.com/marketdata/v1"

_lock = threading.Lock()
_token = {"access": None, "until": 0.0}
_last_error = None


def _secret(name):
    v = os.environ.get(name)
    if v:
        return v
    try:
        import streamlit as st
        if name in st.secrets:
            return str(st.secrets[name])
        for section in st.secrets.values():          # also accept a [schwab] section
            if hasattr(section, "get") and section.get(name):
                return str(section.get(name))
    except Exception:
        pass
    return None


def enabled() -> bool:
    return all(_secret(k) for k in ("SCHWAB_APP_KEY", "SCHWAB_APP_SECRET", "SCHWAB_REFRESH_TOKEN"))


def last_error():
    return _last_error


def _access_token() -> str:
    global _last_error
    with _lock:
        if _token["access"] and time.time() < _token["until"]:
            return _token["access"]
        basic = base64.b64encode(f"{_secret('SCHWAB_APP_KEY')}:{_secret('SCHWAB_APP_SECRET')}".encode()).decode()
        body = urllib.parse.urlencode({"grant_type": "refresh_token",
                                       "refresh_token": _secret("SCHWAB_REFRESH_TOKEN")}).encode()
        req = urllib.request.Request(TOKEN_URL, data=body, method="POST", headers={
            "Authorization": "Basic " + basic, "Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read())
        except Exception as e:
            _last_error = ("Schwab login failed - the 7-day refresh token has probably expired. "
                           f"Paste a new SCHWAB_REFRESH_TOKEN. ({e})")
            raise RuntimeError(_last_error)
        _token["access"] = data["access_token"]
        _token["until"] = time.time() + int(data.get("expires_in", 1800)) - 90
        _last_error = None
        return _token["access"]


def _get(path: str, params: dict, tries: int = 3):
    global _last_error
    url = MARKET_URL + path + "?" + urllib.parse.urlencode(params)
    err = None
    for i in range(tries):
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + _access_token(),
                                                   "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            err = e
            if e.code == 401:
                _token["access"] = None
            elif e.code != 429:
                break
            time.sleep(1.5 * (i + 1))
        except Exception as e:
            err = e
            time.sleep(1.0 * (i + 1))
    _last_error = f"Schwab {path} {params.get('symbol', '')}: {err}"
    raise RuntimeError(_last_error)


def schwab_symbol(ticker: str) -> str:
    """Yahoo-style class shares (BRK-B) -> Schwab style (BRK/B)."""
    return ticker.replace("-", "/") if "-" in ticker and not ticker.startswith("^") else ticker


def price_history(ticker: str, minutes: int | None = 1, days: int = 5, extended: bool = True) -> dict:
    """minutes=1/5/10/15/30 for intraday (days<=10), minutes=None for 1 year of daily bars.
    Returns Schwab's CandleList: {'candles': [{open, high, low, close, volume, datetime(ms)}], 'previousClose': ...}"""
    if minutes:
        params = {"symbol": schwab_symbol(ticker), "periodType": "day", "period": days,
                  "frequencyType": "minute", "frequency": minutes,
                  "needExtendedHoursData": str(extended).lower(), "needPreviousClose": "true"}
    else:
        params = {"symbol": schwab_symbol(ticker), "periodType": "year", "period": 1,
                  "frequencyType": "daily", "frequency": 1, "needPreviousClose": "true"}
    return _get("/pricehistory", params)


def option_chain(ticker: str, from_date: str, to_date: str, strike_count: int = 30) -> dict:
    return _get("/chains", {"symbol": schwab_symbol(ticker), "contractType": "ALL", "strikeCount": strike_count,
                            "fromDate": from_date, "toDate": to_date, "includeUnderlyingQuote": "true"})


def chain_rows(exp_map: dict) -> list[dict]:
    """Flatten callExpDateMap / putExpDateMap into rows (field names cover both bid and bidPrice spellings)."""
    rows = []
    for exp_key, strikes in (exp_map or {}).items():
        exp = exp_key.split(":")[0]
        for contracts in strikes.values():
            for c in contracts:
                iv = c.get("volatility")
                rows.append({
                    "expiry": exp, "symbol": c.get("symbol"), "strike": c.get("strikePrice"),
                    "bid": c.get("bid", c.get("bidPrice")), "ask": c.get("ask", c.get("askPrice")),
                    "last": c.get("last", c.get("lastPrice")), "volume": c.get("totalVolume"),
                    "openInterest": c.get("openInterest"),
                    "impliedVolatility": (iv / 100) if isinstance(iv, (int, float)) and iv > 0 else None,
                    "delta": c.get("delta"), "dte": c.get("daysToExpiration")})
    return rows
