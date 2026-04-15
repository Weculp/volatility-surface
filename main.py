"""
Volatility Surface & Risk API
------------------------------
FastAPI backend serving Yahoo Finance data for the Volatility Surface
Visualizer and the Risk Management Dashboard.

Endpoints:
    GET /                        Health check
    GET /api/options/{ticker}    Options chain payload (calls + puts)
    GET /api/risk-free-rate      Live 13-week T-bill yield (^IRX) as decimal
    GET /api/risk-metrics        Portfolio risk metrics (VaR, ES, MDD, etc.)
"""

import os
from datetime import datetime, timedelta, timezone
from time import time
from typing import Any, Dict

import numpy as np
import pandas as pd
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
import yfinance as yf

import risk_engine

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


def _fetch_stress_prices(ticker_list: list) -> pd.DataFrame:
    """
    Pull a longer price history (going back to 1985 if available) to support
    historical stress-test scenarios that predate the user's lookback window.
    Returns the raw Close-price DataFrame joined across tickers.
    """
    prices = {}
    for ticker in ticker_list:
        try:
            tk = _make_ticker(ticker)
            hist = tk.history(period="max")
            if not hist.empty:
                prices[ticker] = hist["Close"]
        except Exception:
            continue
    if not prices:
        return pd.DataFrame()
    return pd.DataFrame(prices).dropna(how="all")


def _compute_risk_metrics(ticker_list: list, weight_list: list, lookback: int) -> dict:
    """
    Fetch historical prices and compute the full risk payload.

    Produces a nested dict consumed by the Risk Dashboard frontend tabs.
    """
    weight_arr = np.array(weight_list, dtype=np.float64)

    calendar_days = int(lookback * 365 / 252 * 1.15) + 30
    end_date = datetime.now(timezone.utc)
    start_date = end_date - timedelta(days=calendar_days)

    prices_full = {}  # full history per ticker for stress tests
    prices = {}
    for ticker in ticker_list:
        tk = _make_ticker(ticker)
        try:
            hist_full = tk.history(period="max")
        except Exception:
            hist_full = pd.DataFrame()
        if not hist_full.empty:
            prices_full[ticker] = hist_full["Close"]

        hist = tk.history(
            start=start_date.strftime("%Y-%m-%d"),
            end=end_date.strftime("%Y-%m-%d"),
        )
        if hist.empty:
            raise ValueError(f"No price data for '{ticker}'.")
        prices[ticker] = hist["Close"]

    prices_df = pd.DataFrame(prices).dropna()
    if len(prices_df) < 30:
        raise ValueError("Insufficient overlapping price data for the given tickers.")

    if len(prices_df) > lookback + 1:
        prices_df = prices_df.tail(lookback + 1)

    returns_df = prices_df.pct_change().dropna()
    actual_lookback = len(returns_df)

    if len(ticker_list) == 1:
        port_returns = returns_df.iloc[:, 0].values.astype(np.float64)
    else:
        port_returns = (returns_df.values @ weight_arr).astype(np.float64)

    # ==================================================================
    # Core metrics (quick, used on Overview tab)
    # ==================================================================
    var_90 = float(np.percentile(port_returns, 10))
    var_95 = float(np.percentile(port_returns, 5))
    var_99 = float(np.percentile(port_returns, 1))

    es_90 = float(np.mean(port_returns[port_returns <= var_90])) if (port_returns <= var_90).any() else var_90
    es_95 = float(np.mean(port_returns[port_returns <= var_95])) if (port_returns <= var_95).any() else var_95
    es_99 = float(np.mean(port_returns[port_returns <= var_99])) if (port_returns <= var_99).any() else var_99

    cum_returns = np.cumprod(1 + port_returns)
    running_max = np.maximum.accumulate(cum_returns)
    drawdown = (cum_returns - running_max) / running_max
    max_dd = float(np.min(drawdown))

    mdd_end_idx = int(np.argmin(drawdown))
    mdd_start_idx = (
        int(np.argmax(cum_returns[: mdd_end_idx + 1])) if mdd_end_idx > 0 else 0
    )

    ann_vol = float(np.std(port_returns, ddof=1) * np.sqrt(252))
    ann_return = float(cum_returns[-1] ** (252 / actual_lookback) - 1)

    try:
        rfr_cached = _get_cached("__rfr__", ttl=RFR_CACHE_TTL_SECONDS)
        if rfr_cached:
            rfr = rfr_cached["rate"]
        else:
            rfr_data = _fetch_risk_free_rate()
            _store_cache("__rfr__", rfr_data)
            rfr = rfr_data["rate"]
    except Exception:
        rfr = 0.045

    sharpe = float((ann_return - rfr) / ann_vol) if ann_vol > 1e-10 else 0.0
    skewness = float(pd.Series(port_returns).skew()) if len(port_returns) > 2 else 0.0
    excess_kurt = float(pd.Series(port_returns).kurtosis()) if len(port_returns) > 3 else 0.0

    rolling_vol = pd.Series(port_returns).rolling(30).std() * np.sqrt(252)
    rolling_sharpe = _rolling_sharpe(port_returns, window=90, rfr=rfr)

    dates = returns_df.index.strftime("%Y-%m-%d").tolist()

    # ==================================================================
    # Advanced analytics (risk_engine)
    # ==================================================================
    garch_fit = risk_engine.fit_gjr_garch(port_returns)

    var_matrix = risk_engine.multi_horizon_var_matrix(
        port_returns,
        confidences=(0.10, 0.05, 0.01),
        garch_fit=garch_fit,
    )

    vol_models = risk_engine.volatility_model_series(port_returns, garch_fit)

    ratios = risk_engine.performance_ratios(
        port_returns, rfr, ann_return, ann_vol, max_dd,
    )

    dd_analytics = risk_engine.drawdown_analytics(port_returns, dates)

    decomposition = risk_engine.portfolio_decomposition(returns_df, weight_arr, alpha=0.05)

    # Backtest at 95% and 99% using the historical VaR level
    backtest_95 = risk_engine.backtest_var(port_returns, var_95, 0.05)
    backtest_99 = risk_engine.backtest_var(port_returns, var_99, 0.01)

    qq = risk_engine.qq_plot_data(port_returns)
    jb = risk_engine.jarque_bera(port_returns)
    hill = risk_engine.hill_tail_index(port_returns)

    # Stress scenarios use FULL historical prices, weighted by portfolio
    stress_prices_df = pd.DataFrame(prices_full).dropna(how="all") if prices_full else pd.DataFrame()
    if not stress_prices_df.empty:
        # Align column order with ticker_list; fill missing cols with NaN
        for t in ticker_list:
            if t not in stress_prices_df.columns:
                stress_prices_df[t] = np.nan
        stress_prices_df = stress_prices_df[ticker_list].dropna(how="any")
        stress_results = risk_engine.stress_test_scenarios(stress_prices_df, weight_arr)
    else:
        stress_results = []

    monte_carlo = risk_engine.monte_carlo_garch_fan(
        port_returns, garch_fit, n_paths=1000, horizon=252,
    )

    # Worst / Best days table
    order = np.argsort(port_returns)
    worst_n = min(10, len(order))
    best_n = min(10, len(order))
    worst_days = [
        {
            "date": dates[int(i)],
            "return": round(float(port_returns[int(i)]), 6),
        }
        for i in order[:worst_n]
    ]
    best_days = [
        {
            "date": dates[int(i)],
            "return": round(float(port_returns[int(i)]), 6),
        }
        for i in order[-best_n:][::-1]
    ]

    return {
        "tickers": ticker_list,
        "weights": weight_arr.tolist(),
        "lookback": actual_lookback,
        "risk_free_rate": round(rfr, 6),
        "metrics": {
            "var_90": round(var_90, 6),
            "var_95": round(var_95, 6),
            "var_99": round(var_99, 6),
            "es_90": round(es_90, 6),
            "es_95": round(es_95, 6),
            "es_99": round(es_99, 6),
            "max_drawdown": round(max_dd, 6),
            "max_drawdown_start": dates[mdd_start_idx] if dates else None,
            "max_drawdown_end": dates[mdd_end_idx] if dates else None,
            "annualized_volatility": round(ann_vol, 6),
            "annualized_return": round(ann_return, 6),
            "sharpe_ratio": round(sharpe, 4),
            "skewness": round(skewness, 4),
            "kurtosis": round(excess_kurt, 4),
            **ratios,  # sortino, calmar, ulcer_*, omega_0, pain_*, gain_to_pain, tail_ratio, downside_deviation
        },
        "timeseries": {
            "dates": dates,
            "daily_returns": [round(float(r), 8) for r in port_returns],
            "cumulative_returns": [round(float(r), 6) for r in cum_returns],
            "drawdown": [round(float(r), 6) for r in drawdown],
            "rolling_volatility_30d": [
                None if (v is None or np.isnan(v)) else round(float(v), 6)
                for v in rolling_vol.tolist()
            ],
            "rolling_sharpe_90d": rolling_sharpe,
        },
        "var_matrix": var_matrix,
        "volatility_models": vol_models,
        "drawdown_analytics": dd_analytics,
        "decomposition": decomposition,
        "backtest": {
            "var_95": backtest_95,
            "var_99": backtest_99,
        },
        "diagnostics": {
            "qq_plot": qq,
            "jarque_bera": jb,
            "hill_tail_index": hill,
        },
        "stress_test": stress_results,
        "monte_carlo": monte_carlo,
        "extremes": {
            "worst_days": worst_days,
            "best_days": best_days,
        },
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


def _rolling_sharpe(returns: np.ndarray, window: int, rfr: float) -> list:
    """Rolling annualized Sharpe ratio over a trailing `window`-day window."""
    if len(returns) < window:
        return [None] * len(returns)
    s = pd.Series(returns)
    daily_rfr = (1.0 + rfr) ** (1.0 / 252.0) - 1.0
    mean = s.rolling(window).mean()
    std = s.rolling(window).std()
    sharpe = ((mean - daily_rfr) / std) * np.sqrt(252)
    return [
        None if (pd.isna(v) or not np.isfinite(v)) else round(float(v), 4)
        for v in sharpe.tolist()
    ]


@app.get("/api/risk-metrics")
def get_risk_metrics(
    tickers: str = "SPY", weights: str = "1.0", lookback: int = 252
):
    """
    Compute portfolio risk metrics for one or more tickers.

    Query params:
        tickers: comma-separated ticker symbols (e.g. "SPY,QQQ,IWM")
        weights: comma-separated portfolio weights (e.g. "0.5,0.3,0.2")
        lookback: number of trading days (default 252 ~ 1 year)
    """
    ticker_list = [t.strip().upper() for t in tickers.split(",") if t.strip()]
    try:
        weight_list = [float(w.strip()) for w in weights.split(",") if w.strip()]
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid weight values.")

    if not ticker_list:
        raise HTTPException(status_code=400, detail="At least one ticker required.")
    if len(ticker_list) != len(weight_list):
        raise HTTPException(
            status_code=400,
            detail="Number of tickers must match number of weights.",
        )
    if lookback < 30:
        raise HTTPException(
            status_code=400, detail="Lookback must be at least 30 trading days."
        )
    if lookback > 5040:
        raise HTTPException(
            status_code=400,
            detail="Lookback cannot exceed 5040 trading days (~20 years).",
        )

    total_w = sum(weight_list)
    if total_w <= 0:
        raise HTTPException(
            status_code=400, detail="Weights must sum to a positive number."
        )
    weight_list = [w / total_w for w in weight_list]

    cache_key = (
        f"risk_{'_'.join(ticker_list)}"
        f"_{'_'.join(f'{w:.4f}' for w in weight_list)}_{lookback}"
    )
    cached = _get_cached(cache_key)
    if cached is not None:
        return {"cached": True, **cached}

    try:
        payload = _compute_risk_metrics(ticker_list, weight_list, lookback)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Calculation error: {e}")

    _store_cache(cache_key, payload)
    return {"cached": False, **payload}


if __name__ == "__main__":
    import uvicorn

    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run("main:app", host=host, port=port, reload=False)
