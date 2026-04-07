"""
Volatility Surface API
----------------------
Lightweight FastAPI backend that fetches options-chain data from Yahoo Finance
via yfinance, cleans it, caches it for ten minutes, and exposes it as JSON for
the standalone Volatility Surface frontend.

Endpoints:
    GET /                       Health check
    GET /api/options/{ticker}   Options chain payload (calls + puts)
    GET /api/risk-free-rate     Live 13-week T-bill yield (^IRX) as decimal
"""

import os
from datetime import datetime, timezone
from time import time
from typing import Any, Dict

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
import yfinance as yf

try:
    from curl_cffi import requests as curl_requests
    _YF_SESSION = curl_requests.Session(impersonate="chrome")
except Exception:
    _YF_SESSION = None


_ALLOWED_ORIGINS_RAW = os.environ.get(
    "ALLOWED_ORIGINS",
    "http://localhost:5500,http://127.0.0.1:5500",
).strip()

if _ALLOWED_ORIGINS_RAW == "*":
    ALLOWED_ORIGINS = ["*"]
else:
    ALLOWED_ORIGINS = [o.strip() for o in _ALLOWED_ORIGINS_RAW.split(",") if o.strip()]


app = FastAPI(title="Volatility Surface API", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET"],
    allow_headers=["*"],
)


CACHE_TTL_SECONDS = 600
RFR_CACHE_TTL_SECONDS = 3600
_cache: Dict[str, Dict[str, Any]] = {}


def _get_cached(key: str, ttl: int = CACHE_TTL_SECONDS):
    """Return a cached payload if it is still within its TTL window."""
    entry = _cache.get(key)
    if entry is None:
        return None
    if time() - entry["stored_at"] > ttl:
        return None
    return entry["payload"]


def _store_cache(key: str, payload: Dict[str, Any]) -> None:
    """Persist a payload in the in-memory cache with a fresh timestamp."""
    _cache[key] = {"stored_at": time(), "payload": payload}


def _safe_float(value, default=0.0):
    """Coerce a value to float, returning default on failure or NaN."""
    try:
        f = float(value)
        if f != f:
            return default
        return f
    except (TypeError, ValueError):
        return default


def _make_ticker(ticker_symbol: str):
    """Build a yfinance Ticker that uses the curl_cffi session when available."""
    if _YF_SESSION is not None:
        return yf.Ticker(ticker_symbol, session=_YF_SESSION)
    return yf.Ticker(ticker_symbol)


def _fetch_risk_free_rate() -> Dict[str, Any]:
    """
    Pull the latest 13-week US T-bill yield from Yahoo Finance using ticker '^IRX'.

    The yield is reported in percent, so it is divided by 100 to return a decimal
    rate suitable for Black-Scholes pricing.
    """
    tk = _make_ticker("^IRX")
    history = tk.history(period="10d")
    if history.empty:
        raise ValueError("No risk-free rate history available from ^IRX.")
    last_close = float(history["Close"].dropna().iloc[-1])
    rate = last_close / 100.0
    return {
        "rate": rate,
        "ratePercent": last_close,
        "source": "^IRX (13-week US T-bill)",
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


def _fetch_options_chain(ticker_symbol: str) -> Dict[str, Any]:
    """
    Pull the full options chain for a given ticker from Yahoo Finance.

    Returns a dict containing the spot price, fetch timestamp, and a list of
    calls and puts. Each contract row drops NaN IVs, removes contracts with
    zero open interest or zero traded volume, clamps absurd IVs to keep the
    surface clean from illiquid noise, and pre-computes the bid/ask mid for
    downstream Greeks calculations.
    """
    tk = _make_ticker(ticker_symbol)

    history = tk.history(period="5d")
    if history.empty:
        raise ValueError(f"No price data found for ticker '{ticker_symbol}'.")
    spot = float(history["Close"].dropna().iloc[-1])

    expirations = tk.options
    if not expirations:
        raise ValueError(f"No options chain available for '{ticker_symbol}'.")

    dividend_yield = None
    try:
        info = tk.info or {}
        if "dividendYield" in info and info["dividendYield"] is not None:
            dividend_yield = float(info["dividendYield"])
            if dividend_yield > 1.0:
                dividend_yield = dividend_yield / 100.0
    except Exception:
        dividend_yield = None

    today = datetime.now(timezone.utc).date()
    calls_out = []
    puts_out = []

    for exp in expirations:
        try:
            chain = tk.option_chain(exp)
        except Exception:
            continue

        try:
            exp_date = datetime.strptime(exp, "%Y-%m-%d").date()
        except ValueError:
            continue

        dte = (exp_date - today).days
        if dte <= 0:
            continue

        for df, sink in ((chain.calls, calls_out), (chain.puts, puts_out)):
            if df is None or df.empty:
                continue

            cleaned = df.dropna(subset=["impliedVolatility", "strike"]).copy()
            cleaned["openInterest"] = cleaned["openInterest"].fillna(0)
            cleaned["volume"] = cleaned["volume"].fillna(0)
            cleaned = cleaned[
                (cleaned["openInterest"] > 0)
                & (cleaned["volume"] > 0)
                & (cleaned["impliedVolatility"] > 0.01)
                & (cleaned["impliedVolatility"] < 5.0)
            ]

            for _, row in cleaned.iterrows():
                bid = _safe_float(row.get("bid"))
                ask = _safe_float(row.get("ask"))
                last = _safe_float(row.get("lastPrice"))
                mid = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else last
                sink.append(
                    {
                        "strike": float(row["strike"]),
                        "expiration": exp,
                        "dte": int(dte),
                        "iv": float(row["impliedVolatility"]),
                        "volume": int(row["volume"]),
                        "openInterest": int(row["openInterest"]),
                        "bid": bid,
                        "ask": ask,
                        "mid": mid,
                    }
                )

    if not calls_out and not puts_out:
        raise ValueError(
            f"Options chain for '{ticker_symbol}' returned no liquid contracts."
        )

    return {
        "ticker": ticker_symbol.upper(),
        "spot": spot,
        "dividendYield": dividend_yield,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "calls": calls_out,
        "puts": puts_out,
    }


@app.get("/")
def root():
    """Service health endpoint."""
    return {"status": "ok", "service": "Volatility Surface API", "version": "2.0.0"}


@app.get("/api/options/{ticker}")
def get_options(ticker: str):
    """Return a (possibly cached) options-chain payload for the given ticker."""
    ticker = ticker.upper().strip()
    if not ticker or not ticker.replace(".", "").replace("-", "").replace("^", "").isalnum():
        raise HTTPException(status_code=400, detail="Invalid ticker symbol.")

    cached = _get_cached(ticker)
    if cached is not None:
        return {"cached": True, **cached}

    try:
        payload = _fetch_options_chain(ticker)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Upstream error: {e}")

    _store_cache(ticker, payload)
    return {"cached": False, **payload}


@app.get("/api/risk-free-rate")
def get_risk_free_rate():
    """Return the latest 13-week T-bill yield as a decimal rate."""
    cached = _get_cached("__rfr__", ttl=RFR_CACHE_TTL_SECONDS)
    if cached is not None:
        return {"cached": True, **cached}

    try:
        payload = _fetch_risk_free_rate()
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Risk-free rate fetch failed: {e}")

    _store_cache("__rfr__", payload)
    return {"cached": False, **payload}


if __name__ == "__main__":
    import uvicorn

    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run("main:app", host=host, port=port, reload=False)
