"""
Risk Engine
-----------
Pure-numpy/pandas/scipy/arch risk analytics for the Risk Dashboard.

All functions take portfolio (or per-asset) return series as numpy arrays and
return plain dicts/lists that are JSON-serializable by FastAPI.

Organization:
    Section 1  -- Utilities
    Section 2  -- VaR / ES methodologies
    Section 3  -- Multi-horizon VaR matrix
    Section 4  -- Volatility models (rolling, EWMA, GJR-GARCH)
    Section 5  -- Risk-adjusted performance ratios
    Section 6  -- Drawdown analytics
    Section 7  -- Portfolio decomposition (component VaR, correlation, diversification)
    Section 8  -- VaR backtesting (Kupiec, Christoffersen, Basel)
    Section 9  -- Distribution diagnostics (Q-Q, Jarque-Bera, Hill tail index)
    Section 10 -- Stress testing
    Section 11 -- Monte Carlo forward simulation (GARCH)
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from scipy import stats as sps

try:
    from arch import arch_model
    _HAVE_ARCH = True
except Exception:
    _HAVE_ARCH = False


# ========================================================================
# Section 1 -- Utilities
# ========================================================================

SQRT_252 = math.sqrt(252.0)


def _safe(x: Any, default: float = 0.0) -> float:
    """Coerce to float; map NaN/inf/errors to `default`."""
    try:
        f = float(x)
        if not math.isfinite(f):
            return default
        return f
    except (TypeError, ValueError):
        return default


def _round(x: Any, digits: int = 6) -> Optional[float]:
    """Round a number, passing None through."""
    if x is None:
        return None
    try:
        f = float(x)
        if not math.isfinite(f):
            return None
        return round(f, digits)
    except (TypeError, ValueError):
        return None


def _json_series(arr) -> List[Optional[float]]:
    """Serialize a numpy/pandas array to a list of floats (nan -> None)."""
    out: List[Optional[float]] = []
    for v in arr:
        try:
            f = float(v)
            out.append(round(f, 8) if math.isfinite(f) else None)
        except (TypeError, ValueError):
            out.append(None)
    return out


# ========================================================================
# Section 2 -- VaR / ES methodologies
# ========================================================================

def var_historical(returns: np.ndarray, alpha: float) -> Tuple[float, float]:
    """
    Historical VaR & ES at confidence 1-alpha.
        alpha = 0.05 -> 95% VaR
    Returns (VaR, ES), both negative numbers for losses.
    """
    if len(returns) == 0:
        return 0.0, 0.0
    var = float(np.percentile(returns, alpha * 100.0))
    tail = returns[returns <= var]
    es = float(np.mean(tail)) if tail.size else var
    return var, es


def var_parametric(returns: np.ndarray, alpha: float) -> Tuple[float, float]:
    """
    Variance-covariance (normal) VaR & ES.
    VaR = mu + sigma * z_alpha
    ES  = mu - sigma * phi(z) / alpha  (for left-tail losses)
    """
    if len(returns) < 2:
        return 0.0, 0.0
    mu = float(np.mean(returns))
    sigma = float(np.std(returns, ddof=1))
    z = float(sps.norm.ppf(alpha))
    var = mu + sigma * z
    # Normal ES (Rockafellar-Uryasev)
    es = mu - sigma * float(sps.norm.pdf(z)) / alpha
    return var, es


def var_cornish_fisher(returns: np.ndarray, alpha: float) -> Tuple[float, float]:
    """
    Cornish-Fisher modified VaR — skew/kurtosis-adjusted Gaussian VaR.
    Not quite a true ES — we approximate ES by the mean of the tail implied
    by the same CF-adjusted quantile using the empirical distribution.
    """
    if len(returns) < 4:
        return 0.0, 0.0
    mu = float(np.mean(returns))
    sigma = float(np.std(returns, ddof=1))
    s = float(pd.Series(returns).skew())
    k = float(pd.Series(returns).kurtosis())  # excess
    z = float(sps.norm.ppf(alpha))
    z_cf = (
        z
        + (z ** 2 - 1) * s / 6.0
        + (z ** 3 - 3 * z) * k / 24.0
        - (2 * z ** 3 - 5 * z) * s ** 2 / 36.0
    )
    var = mu + sigma * z_cf
    tail = returns[returns <= var]
    es = float(np.mean(tail)) if tail.size else var
    return var, es


def var_bootstrap(
    returns: np.ndarray,
    alpha: float,
    n_boot: int = 1000,
    block_size: int = 1,
    seed: int = 42,
) -> Tuple[float, float, float, float]:
    """
    Bootstrap VaR with a 95% confidence interval.
    If block_size > 1, uses non-overlapping blocks (stationary bootstrap-lite)
    to preserve short-run serial dependence.

    Returns (var_estimate, es_estimate, var_ci_low, var_ci_high).
    """
    if len(returns) < 30:
        var_h, es_h = var_historical(returns, alpha)
        return var_h, es_h, var_h, var_h
    rng = np.random.default_rng(seed)
    n = len(returns)
    var_samples = np.empty(n_boot, dtype=np.float64)
    es_samples = np.empty(n_boot, dtype=np.float64)
    if block_size <= 1:
        for i in range(n_boot):
            sample = rng.choice(returns, size=n, replace=True)
            v = np.percentile(sample, alpha * 100.0)
            var_samples[i] = v
            tail = sample[sample <= v]
            es_samples[i] = tail.mean() if tail.size else v
    else:
        n_blocks = int(np.ceil(n / block_size))
        max_start = n - block_size
        for i in range(n_boot):
            starts = rng.integers(0, max_start + 1, size=n_blocks)
            blocks = [returns[s : s + block_size] for s in starts]
            sample = np.concatenate(blocks)[:n]
            v = np.percentile(sample, alpha * 100.0)
            var_samples[i] = v
            tail = sample[sample <= v]
            es_samples[i] = tail.mean() if tail.size else v
    var_est = float(np.mean(var_samples))
    es_est = float(np.mean(es_samples))
    ci_low = float(np.percentile(var_samples, 2.5))
    ci_high = float(np.percentile(var_samples, 97.5))
    return var_est, es_est, ci_low, ci_high


def var_garch_fhs(
    returns: np.ndarray,
    alpha: float,
    garch_fit: Optional["_GarchFit"] = None,
) -> Tuple[float, float]:
    """
    Filtered Historical Simulation VaR/ES.
    1. Fit GJR-GARCH(1,1) to returns (skip if fit provided).
    2. Standardize returns by conditional sigma -> empirical shock distribution.
    3. 1-day-ahead VaR = mu_forecast + sigma_forecast * quantile(shocks, alpha).
    """
    if garch_fit is None or not garch_fit.ok:
        return var_historical(returns, alpha)

    std_resid = garch_fit.std_resid
    sigma_next = garch_fit.sigma_forecast
    mu_next = garch_fit.mu_forecast

    q = float(np.percentile(std_resid, alpha * 100.0))
    var = mu_next + sigma_next * q
    tail = std_resid[std_resid <= q]
    es = mu_next + sigma_next * (float(np.mean(tail)) if tail.size else q)
    return var, es


def all_var_methods(
    returns: np.ndarray,
    alpha: float,
    garch_fit: Optional["_GarchFit"] = None,
) -> Dict[str, Dict[str, Optional[float]]]:
    """Compute VaR/ES across every supported methodology at a single alpha."""
    out: Dict[str, Dict[str, Optional[float]]] = {}

    v, e = var_historical(returns, alpha)
    out["historical"] = {"var": _round(v), "es": _round(e)}

    v, e = var_parametric(returns, alpha)
    out["parametric"] = {"var": _round(v), "es": _round(e)}

    v, e = var_cornish_fisher(returns, alpha)
    out["cornish_fisher"] = {"var": _round(v), "es": _round(e)}

    v, e, lo, hi = var_bootstrap(returns, alpha, n_boot=500)
    out["bootstrap"] = {
        "var": _round(v),
        "es": _round(e),
        "ci_low": _round(lo),
        "ci_high": _round(hi),
    }

    v, e = var_garch_fhs(returns, alpha, garch_fit)
    out["garch_fhs"] = {"var": _round(v), "es": _round(e)}

    return out


# ========================================================================
# Section 3 -- Multi-horizon VaR matrix
# ========================================================================

HORIZONS_TD = {
    "1d": 1,
    "1w": 5,
    "1m": 21,
    "1q": 63,
    "1y": 252,
}


def multi_horizon_var_matrix(
    returns: np.ndarray,
    confidences: List[float] = (0.10, 0.05, 0.01),
    garch_fit: Optional["_GarchFit"] = None,
) -> Dict[str, Any]:
    """
    Build the full horizon x method x confidence matrix.
    For each horizon, produce VaR/ES via:
      - sqrt_time scaling of 1-day VaR (parametric assumption)
      - overlapping T-day returns when enough data exists
    """
    n = len(returns)
    base_1d = {
        str(int((1 - a) * 100)): all_var_methods(returns, a, garch_fit=garch_fit)
        for a in confidences
    }

    horizon_data: Dict[str, Any] = {}

    for label, td in HORIZONS_TD.items():
        entry: Dict[str, Any] = {"horizon_days": td}

        # sqrt-time scaling: for each method at each conf, scale 1d VaR by sqrt(td)
        sqrt_data: Dict[str, Any] = {}
        for conf_label, methods in base_1d.items():
            sqrt_data[conf_label] = {}
            for m_name, m_vals in methods.items():
                var_scaled = m_vals.get("var")
                es_scaled = m_vals.get("es")
                if var_scaled is not None:
                    var_scaled = _round(var_scaled * math.sqrt(td))
                if es_scaled is not None:
                    es_scaled = _round(es_scaled * math.sqrt(td))
                entry_m: Dict[str, Optional[float]] = {
                    "var": var_scaled,
                    "es": es_scaled,
                }
                if "ci_low" in m_vals and m_vals["ci_low"] is not None:
                    entry_m["ci_low"] = _round(m_vals["ci_low"] * math.sqrt(td))
                if "ci_high" in m_vals and m_vals["ci_high"] is not None:
                    entry_m["ci_high"] = _round(m_vals["ci_high"] * math.sqrt(td))
                sqrt_data[conf_label][m_name] = entry_m
        entry["sqrt_time"] = sqrt_data

        # Overlapping T-day compound returns
        overlap_data: Dict[str, Any] = {}
        if td == 1:
            overlap_returns = returns
        elif n >= td * 3:
            series = pd.Series(returns)
            log_ret = np.log(1.0 + series)
            T = int(td)
            sum_log = log_ret.rolling(T).sum().dropna()
            overlap_returns = (np.exp(sum_log) - 1.0).values
        else:
            overlap_returns = None

        if overlap_returns is not None and len(overlap_returns) >= 20:
            for a in confidences:
                conf_label = str(int((1 - a) * 100))
                v, e = var_historical(overlap_returns, a)
                overlap_data[conf_label] = {
                    "historical": {"var": _round(v), "es": _round(e)},
                    "sample_size": int(len(overlap_returns)),
                }
        entry["overlapping"] = overlap_data

        horizon_data[label] = entry

    return {
        "horizons": horizon_data,
        "base_1d": base_1d,
    }


# ========================================================================
# Section 4 -- Volatility models
# ========================================================================

def ewma_vol_series(returns: np.ndarray, lam: float = 0.94) -> np.ndarray:
    """
    RiskMetrics EWMA variance:  sigma_t^2 = lam * sigma_{t-1}^2 + (1-lam) * r_{t-1}^2
    Returns annualized volatility series aligned to `returns`.
    """
    n = len(returns)
    if n == 0:
        return np.array([], dtype=np.float64)
    var = np.empty(n, dtype=np.float64)
    # seed with sample variance of first 20 obs (or first obs^2)
    seed = float(np.var(returns[: min(20, n)], ddof=1)) if n > 1 else float(returns[0] ** 2)
    var[0] = seed
    for t in range(1, n):
        var[t] = lam * var[t - 1] + (1 - lam) * returns[t - 1] ** 2
    return np.sqrt(var) * SQRT_252


class _GarchFit:
    """Container for GJR-GARCH(1,1) fit artifacts."""

    def __init__(
        self,
        ok: bool,
        cond_vol_daily: np.ndarray,
        std_resid: np.ndarray,
        sigma_forecast: float,
        mu_forecast: float,
        params: Optional[Dict[str, float]] = None,
        loglik: Optional[float] = None,
        aic: Optional[float] = None,
        bic: Optional[float] = None,
        error: Optional[str] = None,
    ):
        self.ok = ok
        self.cond_vol_daily = cond_vol_daily
        self.std_resid = std_resid
        self.sigma_forecast = sigma_forecast
        self.mu_forecast = mu_forecast
        self.params = params or {}
        self.loglik = loglik
        self.aic = aic
        self.bic = bic
        self.error = error


def fit_gjr_garch(returns: np.ndarray) -> _GarchFit:
    """
    Fit a GJR-GARCH(1,1) with Student-t innovations (robust to fat tails).
    Returns a _GarchFit with conditional daily volatility series, standardized
    residuals, and next-day sigma/mu forecasts.

    If the `arch` package is unavailable or the fit fails, returns an ok=False
    object with a sensible fallback (rolling 30d vol, zero-mean residuals).
    """
    n = len(returns)
    if n < 60 or not _HAVE_ARCH:
        rolling = pd.Series(returns).rolling(30).std().bfill().values
        fallback_vol = rolling if len(rolling) else np.full(n, np.std(returns) or 0.01)
        std_resid = returns - float(np.mean(returns))
        sigma = float(fallback_vol[-1]) if len(fallback_vol) else 0.01
        if sigma > 0:
            std_resid = std_resid / sigma
        return _GarchFit(
            ok=False,
            cond_vol_daily=fallback_vol,
            std_resid=std_resid,
            sigma_forecast=sigma,
            mu_forecast=float(np.mean(returns)),
            error="arch unavailable or sample too small",
        )

    try:
        # Scale to pct returns for numerical stability (arch prefers ~1 magnitudes)
        scaled = returns * 100.0
        am = arch_model(
            scaled,
            mean="Constant",
            vol="GARCH",
            p=1,
            o=1,
            q=1,
            dist="t",
            rescale=False,
        )
        res = am.fit(disp="off", show_warning=False, options={"maxiter": 200})
        cond_vol_scaled = np.asarray(res.conditional_volatility)
        cond_vol = cond_vol_scaled / 100.0  # back to decimal
        mu_hat = float(res.params.get("mu", 0.0)) / 100.0
        std_resid = (returns - mu_hat) / cond_vol
        # Forecast 1 step ahead
        fc = res.forecast(horizon=1, reindex=False)
        var_next = float(fc.variance.values[-1, 0]) / 10000.0
        sigma_next = math.sqrt(var_next) if var_next > 0 else float(cond_vol[-1])
        return _GarchFit(
            ok=True,
            cond_vol_daily=cond_vol,
            std_resid=std_resid,
            sigma_forecast=sigma_next,
            mu_forecast=mu_hat,
            params={
                "mu": float(res.params.get("mu", 0.0)) / 100.0,
                "omega": float(res.params.get("omega", 0.0)) / 10000.0,
                "alpha[1]": float(res.params.get("alpha[1]", 0.0)),
                "gamma[1]": float(res.params.get("gamma[1]", 0.0)),
                "beta[1]": float(res.params.get("beta[1]", 0.0)),
                "nu": float(res.params.get("nu", 0.0)),
            },
            loglik=float(res.loglikelihood),
            aic=float(res.aic),
            bic=float(res.bic),
        )
    except Exception as e:
        rolling = pd.Series(returns).rolling(30).std().bfill().values
        fallback_vol = rolling if len(rolling) else np.full(n, np.std(returns) or 0.01)
        return _GarchFit(
            ok=False,
            cond_vol_daily=fallback_vol,
            std_resid=(returns - float(np.mean(returns))),
            sigma_forecast=float(fallback_vol[-1]) if len(fallback_vol) else 0.01,
            mu_forecast=float(np.mean(returns)),
            error=str(e)[:200],
        )


def volatility_model_series(
    returns: np.ndarray,
    garch_fit: _GarchFit,
) -> Dict[str, Any]:
    """
    Build a dict of annualized volatility series for frontend overlay:
      - rolling_30d
      - ewma_0.94
      - garch (cond vol series)
    Plus 1-day-ahead vol forecasts from each model.
    """
    n = len(returns)
    rolling = pd.Series(returns).rolling(30).std() * SQRT_252
    ewma = ewma_vol_series(returns, lam=0.94)
    garch_ann = garch_fit.cond_vol_daily * SQRT_252 if garch_fit.cond_vol_daily is not None else np.full(n, np.nan)

    # Forecasts (annualized for display)
    ewma_forecast = _round(
        math.sqrt(
            0.94 * (ewma[-1] / SQRT_252) ** 2 + 0.06 * (returns[-1] ** 2)
        ) * SQRT_252
    ) if n > 0 and not np.isnan(ewma[-1]) else None
    garch_forecast = _round(garch_fit.sigma_forecast * SQRT_252) if garch_fit.ok else None
    rolling_forecast = _round(float(rolling.iloc[-1])) if n > 0 and not pd.isna(rolling.iloc[-1]) else None

    return {
        "series": {
            "rolling_30d": _json_series(rolling.values),
            "ewma_094": _json_series(ewma),
            "garch": _json_series(garch_ann),
        },
        "forecast_1d_annualized": {
            "rolling_30d": rolling_forecast,
            "ewma_094": ewma_forecast,
            "garch": garch_forecast,
        },
        "garch_params": garch_fit.params if garch_fit.ok else None,
        "garch_diagnostics": {
            "ok": garch_fit.ok,
            "loglik": _round(garch_fit.loglik) if garch_fit.loglik is not None else None,
            "aic": _round(garch_fit.aic) if garch_fit.aic is not None else None,
            "bic": _round(garch_fit.bic) if garch_fit.bic is not None else None,
            "error": garch_fit.error,
        },
    }


# ========================================================================
# Section 5 -- Risk-adjusted performance ratios
# ========================================================================

def performance_ratios(
    returns: np.ndarray,
    risk_free_rate: float,
    ann_return: float,
    ann_vol: float,
    max_drawdown: float,
) -> Dict[str, Optional[float]]:
    """
    Compute a full suite of performance ratios.

    - sharpe      : (ann_ret - rfr) / ann_vol
    - sortino     : (ann_ret - rfr) / downside_vol (annualized)
    - calmar      : CAGR / |MDD|
    - ulcer_idx   : RMS of drawdown depths (in %)
    - ulcer_perf  : (ann_ret - rfr) / ulcer_idx
    - omega       : Probability-weighted gains/losses at threshold 0
    - pain_index  : mean of |drawdown|
    - pain_ratio  : (ann_ret - rfr) / pain_index
    - gain_to_pain: sum(positive returns) / |sum(negative returns)|
    - tail_ratio  : |95th percentile| / |5th percentile|
    - downside_dev: annualized std of below-zero returns
    """
    ratios: Dict[str, Optional[float]] = {}
    if len(returns) < 2:
        return {k: None for k in [
            "sharpe", "sortino", "calmar", "ulcer_index", "ulcer_performance",
            "omega_0", "pain_index", "pain_ratio", "gain_to_pain", "tail_ratio",
            "downside_deviation",
        ]}

    daily_rfr = (1.0 + risk_free_rate) ** (1.0 / 252.0) - 1.0
    excess = returns - daily_rfr

    # Sharpe
    if ann_vol > 1e-10:
        ratios["sharpe"] = _round((ann_return - risk_free_rate) / ann_vol, 4)
    else:
        ratios["sharpe"] = None

    # Sortino (using MAR=0 for downside dev; classic formulation)
    downside = returns[returns < 0]
    if len(downside) > 1:
        dd_std = float(np.std(downside, ddof=1))
        dd_std_ann = dd_std * SQRT_252
        ratios["downside_deviation"] = _round(dd_std_ann, 4)
        if dd_std_ann > 1e-10:
            ratios["sortino"] = _round((ann_return - risk_free_rate) / dd_std_ann, 4)
        else:
            ratios["sortino"] = None
    else:
        ratios["downside_deviation"] = None
        ratios["sortino"] = None

    # Calmar
    if abs(max_drawdown) > 1e-10:
        ratios["calmar"] = _round(ann_return / abs(max_drawdown), 4)
    else:
        ratios["calmar"] = None

    # Ulcer (computed on drawdown series in percent)
    cum = np.cumprod(1.0 + returns)
    running_max = np.maximum.accumulate(cum)
    dd = (cum - running_max) / running_max * 100.0  # percent
    ulcer = float(math.sqrt(np.mean(dd ** 2))) if len(dd) else 0.0
    ratios["ulcer_index"] = _round(ulcer, 4)
    if ulcer > 1e-10:
        ratios["ulcer_performance"] = _round((ann_return - risk_free_rate) * 100.0 / ulcer, 4)
    else:
        ratios["ulcer_performance"] = None

    # Omega (threshold = 0)
    gains = np.maximum(returns, 0).sum()
    losses = np.abs(np.minimum(returns, 0)).sum()
    ratios["omega_0"] = _round(gains / losses, 4) if losses > 1e-12 else None

    # Pain
    pain = float(np.mean(np.abs(dd / 100.0))) if len(dd) else 0.0
    ratios["pain_index"] = _round(pain, 6)
    if pain > 1e-10:
        ratios["pain_ratio"] = _round((ann_return - risk_free_rate) / pain, 4)
    else:
        ratios["pain_ratio"] = None

    # Gain-to-pain (monthly-style but computed daily here)
    pos = returns[returns > 0].sum()
    neg = abs(returns[returns < 0].sum())
    ratios["gain_to_pain"] = _round(pos / neg, 4) if neg > 1e-12 else None

    # Tail ratio
    p95 = float(np.percentile(returns, 95))
    p05 = float(np.percentile(returns, 5))
    if abs(p05) > 1e-12:
        ratios["tail_ratio"] = _round(abs(p95) / abs(p05), 4)
    else:
        ratios["tail_ratio"] = None

    return ratios


# ========================================================================
# Section 6 -- Drawdown analytics
# ========================================================================

def drawdown_analytics(returns: np.ndarray, dates: List[str]) -> Dict[str, Any]:
    """
    Compute drawdown series and derived stats:
      - drawdown series (decimal)
      - top N drawdown periods with start/trough/end dates, depth, duration, recovery
      - underwater time percentage
      - CDaR_95 : average of worst 5% of drawdown depths
      - avg drawdown
    """
    n = len(returns)
    if n == 0:
        return {"drawdown_series": [], "top_drawdowns": [], "underwater_pct": 0.0,
                "cdar_95": 0.0, "avg_drawdown": 0.0}

    cum = np.cumprod(1.0 + returns)
    running_max = np.maximum.accumulate(cum)
    dd = (cum - running_max) / running_max

    # Identify drawdown episodes: periods where dd < 0 between new highs.
    episodes = []
    in_dd = False
    start_idx = 0
    peak_idx = 0
    trough_idx = 0
    trough_val = 0.0
    for i in range(n):
        if not in_dd:
            if dd[i] < -1e-10:
                in_dd = True
                start_idx = i - 1 if i > 0 else 0
                peak_idx = start_idx
                trough_idx = i
                trough_val = dd[i]
        else:
            if dd[i] < trough_val:
                trough_val = dd[i]
                trough_idx = i
            if dd[i] >= -1e-10:  # recovered
                end_idx = i
                episodes.append({
                    "peak_idx": peak_idx,
                    "trough_idx": trough_idx,
                    "end_idx": end_idx,
                    "depth": float(trough_val),
                    "duration_days": int(end_idx - peak_idx),
                    "time_to_trough": int(trough_idx - peak_idx),
                    "recovery_days": int(end_idx - trough_idx),
                    "recovered": True,
                })
                in_dd = False
                trough_val = 0.0

    # Trailing open drawdown
    if in_dd:
        episodes.append({
            "peak_idx": peak_idx,
            "trough_idx": trough_idx,
            "end_idx": n - 1,
            "depth": float(trough_val),
            "duration_days": int(n - 1 - peak_idx),
            "time_to_trough": int(trough_idx - peak_idx),
            "recovery_days": None,
            "recovered": False,
        })

    # Sort by depth (most negative first)
    episodes.sort(key=lambda e: e["depth"])
    top_n = episodes[:5]
    top_drawdowns = []
    for ep in top_n:
        top_drawdowns.append({
            "peak_date": dates[ep["peak_idx"]] if dates else None,
            "trough_date": dates[ep["trough_idx"]] if dates else None,
            "end_date": dates[ep["end_idx"]] if dates and ep["end_idx"] < len(dates) else None,
            "depth": _round(ep["depth"]),
            "duration_days": ep["duration_days"],
            "time_to_trough_days": ep["time_to_trough"],
            "recovery_days": ep["recovery_days"],
            "recovered": ep["recovered"],
        })

    # Underwater time: fraction of days where dd < -0.001
    underwater_pct = float(np.mean(dd < -1e-3)) * 100.0

    # CDaR_95: mean of worst 5% of drawdown depths
    dd_sorted = np.sort(dd)  # most negative first
    cutoff = max(1, int(0.05 * len(dd_sorted)))
    cdar_95 = float(np.mean(dd_sorted[:cutoff]))

    # Avg drawdown
    neg_dd = dd[dd < -1e-10]
    avg_dd = float(np.mean(neg_dd)) if neg_dd.size else 0.0

    return {
        "top_drawdowns": top_drawdowns,
        "underwater_pct": _round(underwater_pct, 2),
        "cdar_95": _round(cdar_95),
        "avg_drawdown": _round(avg_dd),
        "n_episodes": len(episodes),
    }


# ========================================================================
# Section 7 -- Portfolio decomposition
# ========================================================================

def portfolio_decomposition(
    returns_df: pd.DataFrame,
    weights: np.ndarray,
    alpha: float = 0.05,
) -> Dict[str, Any]:
    """
    Multi-asset risk decomposition under Gaussian/Euler assumptions.

      Sigma = cov(returns_df)
      sigma_p^2 = w' Sigma w
      marginal VaR_i = w' Sigma[:,i] / sigma_p * z_alpha
      component VaR_i = w_i * marginal VaR_i
      sum(component VaR) = VaR_parametric

    Also computes:
      - correlation matrix
      - diversification ratio = (w' sigma) / sigma_p
      - effective N = 1 / sum(w^2)
      - entropy-based effective N
    """
    n_assets = returns_df.shape[1]
    if n_assets < 2:
        return {"available": False, "reason": "Single-asset portfolio"}

    cov = returns_df.cov().values
    corr = returns_df.corr().values
    sigmas = np.sqrt(np.diag(cov))

    port_var = float(weights @ cov @ weights)
    port_sigma = math.sqrt(port_var) if port_var > 0 else 0.0

    z = float(sps.norm.ppf(alpha))  # negative
    if port_sigma > 1e-12:
        marginal_var = (cov @ weights) / port_sigma * z
    else:
        marginal_var = np.zeros(n_assets)
    component_var = weights * marginal_var
    total_component_var = float(np.sum(component_var))

    # Risk contribution percentage
    if abs(total_component_var) > 1e-12:
        risk_contrib_pct = component_var / total_component_var * 100.0
    else:
        risk_contrib_pct = np.zeros(n_assets)

    # Diversification ratio
    weighted_sigma = float(weights @ sigmas)
    diversification_ratio = (
        weighted_sigma / port_sigma if port_sigma > 1e-12 else 1.0
    )

    # Effective N (inverse HHI)
    effective_n_hhi = 1.0 / float(np.sum(weights ** 2)) if np.sum(weights ** 2) > 0 else 0.0

    # Entropy-based effective N
    w_pos = weights[weights > 0]
    if len(w_pos) > 1:
        entropy = -float(np.sum(w_pos * np.log(w_pos)))
        effective_n_entropy = math.exp(entropy)
    else:
        effective_n_entropy = float(len(w_pos))

    tickers = list(returns_df.columns)
    per_asset = []
    for i, t in enumerate(tickers):
        per_asset.append({
            "ticker": t,
            "weight": _round(float(weights[i]), 6),
            "daily_vol": _round(float(sigmas[i]), 6),
            "ann_vol": _round(float(sigmas[i]) * SQRT_252, 6),
            "marginal_var_95": _round(float(marginal_var[i])),
            "component_var_95": _round(float(component_var[i])),
            "risk_contribution_pct": _round(float(risk_contrib_pct[i]), 2),
        })

    return {
        "available": True,
        "tickers": tickers,
        "per_asset": per_asset,
        "correlation_matrix": [[_round(c, 4) for c in row] for row in corr],
        "covariance_matrix": [[_round(c, 8) for c in row] for row in cov],
        "diversification_ratio": _round(diversification_ratio, 4),
        "effective_n_hhi": _round(effective_n_hhi, 3),
        "effective_n_entropy": _round(effective_n_entropy, 3),
        "portfolio_var_95_param": _round(float(port_sigma * z)),
        "portfolio_daily_vol": _round(port_sigma, 6),
        "portfolio_ann_vol": _round(port_sigma * SQRT_252, 6),
    }


# ========================================================================
# Section 8 -- VaR backtesting
# ========================================================================

def kupiec_pof_test(n_obs: int, n_breaches: int, alpha: float) -> Dict[str, Any]:
    """
    Kupiec unconditional coverage test (POF = Proportion of Failures).
    H0: observed breach rate equals alpha.
    LR_POF = -2 * ln[ ((1-alpha)^(N-x) * alpha^x) / ((1-p_hat)^(N-x) * p_hat^x) ]
    Under H0, LR_POF ~ chi^2(1).
    """
    if n_obs < 10 or n_breaches < 0:
        return {"lr": None, "p_value": None, "reject_5pct": None, "observed_rate": None, "expected_rate": alpha}
    p_hat = n_breaches / n_obs
    # Avoid log(0)
    if n_breaches == 0:
        # numerator: alpha^0 * (1-alpha)^N, denominator: 1^0 * 1^N  -> ratio = (1-alpha)^N
        lr = -2.0 * (n_obs * math.log(1 - alpha))
    elif n_breaches == n_obs:
        lr = -2.0 * (n_obs * math.log(alpha))
    else:
        num = (n_obs - n_breaches) * math.log(1 - alpha) + n_breaches * math.log(alpha)
        den = (n_obs - n_breaches) * math.log(1 - p_hat) + n_breaches * math.log(p_hat)
        lr = -2.0 * (num - den)
    p_value = float(1.0 - sps.chi2.cdf(lr, df=1))
    return {
        "lr": _round(lr, 4),
        "p_value": _round(p_value, 4),
        "reject_5pct": p_value < 0.05,
        "observed_rate": _round(p_hat, 4),
        "expected_rate": alpha,
        "n_breaches": n_breaches,
        "n_obs": n_obs,
    }


def christoffersen_independence_test(breaches: np.ndarray) -> Dict[str, Any]:
    """
    Christoffersen independence test.
    Transition counts for breach-dummy series b_t:
      n00 = #{b_t-1=0, b_t=0}  etc.
    H0: P(b_t=1 | b_t-1=0) == P(b_t=1 | b_t-1=1)  (no clustering).
    """
    b = np.asarray(breaches, dtype=int)
    if len(b) < 20:
        return {"lr": None, "p_value": None, "reject_5pct": None, "n01": 0, "n10": 0, "n11": 0}

    n00 = n01 = n10 = n11 = 0
    for i in range(1, len(b)):
        a_, c_ = b[i - 1], b[i]
        if a_ == 0 and c_ == 0: n00 += 1
        elif a_ == 0 and c_ == 1: n01 += 1
        elif a_ == 1 and c_ == 0: n10 += 1
        else: n11 += 1

    # pi0 = P(b=1 | b_-1=0); pi1 = P(b=1 | b_-1=1); pi = P(b=1) unconditional
    pi0 = n01 / (n00 + n01) if (n00 + n01) > 0 else 0.0
    pi1 = n11 / (n10 + n11) if (n10 + n11) > 0 else 0.0
    pi = (n01 + n11) / (n00 + n01 + n10 + n11) if (n00 + n01 + n10 + n11) > 0 else 0.0

    def _safe_log(p):
        return math.log(p) if p > 1e-12 else 0.0

    ln_l_indep = (
        (n00 + n10) * _safe_log(1 - pi) + (n01 + n11) * _safe_log(pi)
    )
    ln_l_markov = (
        n00 * _safe_log(1 - pi0) + n01 * _safe_log(pi0)
        + n10 * _safe_log(1 - pi1) + n11 * _safe_log(pi1)
    )
    lr = -2.0 * (ln_l_indep - ln_l_markov)
    p_value = float(1.0 - sps.chi2.cdf(max(0.0, lr), df=1))
    return {
        "lr": _round(lr, 4),
        "p_value": _round(p_value, 4),
        "reject_5pct": p_value < 0.05,
        "n00": n00, "n01": n01, "n10": n10, "n11": n11,
        "pi0": _round(pi0, 4),
        "pi1": _round(pi1, 4),
    }


def basel_traffic_light(n_obs: int, n_breaches: int, alpha: float = 0.01) -> Dict[str, Any]:
    """
    Basel III traffic-light zone based on 99% VaR exceedances in trailing 250 days.
    Default thresholds (Basel Committee on Banking Supervision):
      Green  : 0-4 breaches
      Yellow : 5-9 breaches
      Red    : 10+ breaches
    We generalize by computing cumulative probability of <= n_breaches under
    Binomial(n_obs, alpha).
    """
    # Normalize to a 250-day equivalent count
    if n_obs <= 0:
        return {"zone": "n/a", "breaches": 0, "n_obs": 0, "p_cumulative": None}
    cdf = float(sps.binom.cdf(n_breaches, n_obs, alpha))
    if cdf < 0.95:
        zone = "green"
    elif cdf < 0.9999:
        zone = "yellow"
    else:
        zone = "red"
    return {
        "zone": zone,
        "breaches": int(n_breaches),
        "n_obs": int(n_obs),
        "expected": _round(alpha * n_obs, 2),
        "p_cumulative": _round(cdf, 6),
    }


def backtest_var(returns: np.ndarray, var_level: float, alpha: float) -> Dict[str, Any]:
    """
    Backtest a constant VaR threshold against the historical returns series.
    For a dynamic (time-varying) VaR, this simplified constant test is still
    a useful sanity check.
    """
    breaches = (returns < var_level).astype(int)
    n_breaches = int(breaches.sum())
    n_obs = len(returns)

    kupiec = kupiec_pof_test(n_obs, n_breaches, alpha)
    ind = christoffersen_independence_test(breaches)
    basel = basel_traffic_light(n_obs, n_breaches, alpha)

    # Breach indices for plotting
    breach_idx = np.where(breaches == 1)[0].tolist()

    return {
        "var_level": _round(var_level),
        "alpha": alpha,
        "n_breaches": n_breaches,
        "n_obs": n_obs,
        "observed_rate": _round(n_breaches / n_obs, 4) if n_obs else None,
        "expected_rate": alpha,
        "kupiec": kupiec,
        "christoffersen": ind,
        "basel": basel,
        "breach_indices": breach_idx,
    }


# ========================================================================
# Section 9 -- Distribution diagnostics
# ========================================================================

def qq_plot_data(returns: np.ndarray, n_points: int = 200) -> Dict[str, Any]:
    """
    Empirical vs theoretical-normal Q-Q plot.
    Uses mean/std of sample for the theoretical line.
    """
    n = len(returns)
    if n < 10:
        return {"points": [], "line": None}
    sorted_r = np.sort(returns)
    mu = float(np.mean(returns))
    sigma = float(np.std(returns, ddof=1))

    # Subsample if huge
    if n > n_points:
        idx = np.linspace(0, n - 1, n_points).astype(int)
        sorted_r = sorted_r[idx]
        m = n_points
    else:
        m = n

    probs = (np.arange(1, m + 1) - 0.5) / m
    theo_q = sps.norm.ppf(probs, loc=mu, scale=sigma)

    points = [
        {"theo": _round(float(t), 8), "emp": _round(float(e), 8)}
        for t, e in zip(theo_q, sorted_r)
    ]

    # Identity-ish line: from min to max theoretical quantile
    line = {
        "from": {"x": _round(float(theo_q[0]), 8), "y": _round(float(theo_q[0]), 8)},
        "to": {"x": _round(float(theo_q[-1]), 8), "y": _round(float(theo_q[-1]), 8)},
    }
    return {"points": points, "line": line, "mu": _round(mu, 8), "sigma": _round(sigma, 8)}


def jarque_bera(returns: np.ndarray) -> Dict[str, Any]:
    if len(returns) < 4:
        return {"stat": None, "p_value": None, "reject_normal_5pct": None}
    jb, p = sps.jarque_bera(returns)
    return {
        "stat": _round(float(jb), 4),
        "p_value": _round(float(p), 6),
        "reject_normal_5pct": bool(p < 0.05),
    }


def hill_tail_index(returns: np.ndarray, k_frac: float = 0.1) -> Dict[str, Any]:
    """
    Hill estimator of the (right) tail index for |returns| > 0.
    We use the left tail (losses), taking |returns[returns<0]|, and estimate
    alpha from the top k observations.
    alpha_hat = 1 / mean(log(X_(i)) - log(X_(k+1)))  for i=1..k
    The 'effective' tail alpha: Gaussian has infinite alpha; power-law tails
    give finite alpha (often 3-5 for equities).
    """
    losses = np.abs(returns[returns < 0])
    if len(losses) < 30:
        return {"alpha": None, "k": 0, "method": "hill_left_tail", "note": "insufficient data"}
    x = np.sort(losses)[::-1]  # descending
    k = max(5, int(k_frac * len(x)))
    k = min(k, len(x) - 1)
    if k < 2 or x[k] <= 0:
        return {"alpha": None, "k": k}
    logs = np.log(x[:k]) - math.log(x[k])
    mean_log = float(np.mean(logs))
    alpha = 1.0 / mean_log if mean_log > 1e-12 else None
    return {"alpha": _round(alpha, 3) if alpha else None, "k": int(k), "method": "hill_left_tail"}


# ========================================================================
# Section 10 -- Stress testing
# ========================================================================

# Known historical stress episodes. Each scenario specifies a date (trough of the shock)
# and a window around it. Returns during the window are applied to current weights.
HISTORICAL_SCENARIOS = [
    {"key": "black_monday_1987", "name": "Black Monday 1987", "date": "1987-10-19", "window_days": 5},
    {"key": "asian_crisis_1997", "name": "Asian Crisis 1997", "date": "1997-10-27", "window_days": 5},
    {"key": "russia_ltcm_1998", "name": "Russia/LTCM 1998", "date": "1998-08-31", "window_days": 10},
    {"key": "dotcom_crash_2000", "name": "Dot-com Crash 2000", "date": "2000-04-14", "window_days": 5},
    {"key": "sept_11_2001", "name": "Sept 11, 2001", "date": "2001-09-17", "window_days": 5},
    {"key": "gfc_lehman_2008", "name": "Lehman Collapse 2008", "date": "2008-09-29", "window_days": 10},
    {"key": "gfc_trough_2009", "name": "GFC Trough 2009", "date": "2009-03-09", "window_days": 5},
    {"key": "flash_crash_2010", "name": "Flash Crash 2010", "date": "2010-05-06", "window_days": 3},
    {"key": "eu_crisis_2011", "name": "Eurozone Crisis 2011", "date": "2011-08-08", "window_days": 5},
    {"key": "china_aug_2015", "name": "China Devaluation 2015", "date": "2015-08-24", "window_days": 5},
    {"key": "volmageddon_2018", "name": "Volmageddon 2018", "date": "2018-02-05", "window_days": 3},
    {"key": "covid_crash_2020", "name": "COVID Crash 2020", "date": "2020-03-16", "window_days": 10},
    {"key": "inflation_shock_2022", "name": "Inflation/Rates 2022", "date": "2022-09-13", "window_days": 5},
    {"key": "svb_march_2023", "name": "SVB/Banking 2023", "date": "2023-03-13", "window_days": 5},
]


def stress_test_scenarios(
    prices_df: pd.DataFrame,
    weights: np.ndarray,
) -> List[Dict[str, Any]]:
    """
    For each historical scenario, pull the price window from yfinance-level data
    (caller must pass a prices_df that already contains those dates if available)
    and compute cumulative portfolio return over the window.
    Scenarios with missing data are flagged as n/a.
    """
    results = []
    for sc in HISTORICAL_SCENARIOS:
        center = pd.Timestamp(sc["date"])
        window = sc["window_days"]
        start = center - pd.Timedelta(days=window)
        end = center + pd.Timedelta(days=window)
        try:
            tz = prices_df.index.tz
            if tz is not None:
                start = start.tz_localize(tz) if start.tzinfo is None else start.tz_convert(tz)
                end = end.tz_localize(tz) if end.tzinfo is None else end.tz_convert(tz)
        except Exception:
            pass

        slice_df = prices_df.loc[(prices_df.index >= start) & (prices_df.index <= end)]
        if slice_df.shape[0] < 2:
            results.append({**sc, "available": False, "portfolio_return": None,
                            "worst_day": None, "per_asset": []})
            continue

        ret = slice_df.pct_change().dropna()
        if ret.empty:
            results.append({**sc, "available": False, "portfolio_return": None,
                            "worst_day": None, "per_asset": []})
            continue

        if ret.shape[1] == 1:
            port_ret = ret.iloc[:, 0].values
        else:
            port_ret = (ret.values @ weights).astype(np.float64)

        cum_port = float(np.prod(1.0 + port_ret) - 1.0)
        worst_day = float(np.min(port_ret))

        per_asset = []
        for i, col in enumerate(ret.columns):
            ticker_ret = ret[col].values
            cum_ticker = float(np.prod(1.0 + ticker_ret) - 1.0)
            per_asset.append({
                "ticker": col,
                "return": _round(cum_ticker),
                "worst_day": _round(float(np.min(ticker_ret))),
            })

        results.append({
            **sc,
            "available": True,
            "portfolio_return": _round(cum_port),
            "worst_day": _round(worst_day),
            "window_start": slice_df.index[0].strftime("%Y-%m-%d"),
            "window_end": slice_df.index[-1].strftime("%Y-%m-%d"),
            "per_asset": per_asset,
        })
    return results


# ========================================================================
# Section 11 -- Monte Carlo forward simulation
# ========================================================================

def monte_carlo_garch_fan(
    returns: np.ndarray,
    garch_fit: _GarchFit,
    n_paths: int = 1000,
    horizon: int = 252,
    seed: int = 42,
) -> Dict[str, Any]:
    """
    Simulate `n_paths` forward-day paths for `horizon` steps using either:
      - the fitted GJR-GARCH process (parametric re-sampling with Student-t shocks), or
      - historical bootstrap of returns if GARCH is unavailable.

    Returns percentile fan chart data (5/25/50/75/95) + summary stats.
    """
    rng = np.random.default_rng(seed)

    if garch_fit.ok and _HAVE_ARCH:
        # Parametric simulation under GJR-GARCH with Student-t innovations.
        p = garch_fit.params
        mu = p.get("mu", 0.0)
        omega = p.get("omega", 1e-6)
        alpha = p.get("alpha[1]", 0.05)
        gamma = p.get("gamma[1]", 0.05)
        beta = p.get("beta[1]", 0.9)
        nu = max(2.5, p.get("nu", 7.0))

        # Seed state from last observed daily residuals
        last_sigma = float(garch_fit.sigma_forecast)
        last_eps = float(returns[-1] - mu)

        # Standardized Student-t shocks (scaled so variance = 1)
        std_factor = math.sqrt((nu - 2.0) / nu) if nu > 2.0 else 1.0

        sigmas = np.full((n_paths,), last_sigma)
        prev_eps = np.full((n_paths,), last_eps)
        log_path = np.zeros((n_paths, horizon))
        sigma_path = np.zeros((n_paths, horizon))

        for t in range(horizon):
            # Update variance using GJR asymmetry
            neg_mask = (prev_eps < 0).astype(np.float64)
            var_t = (
                omega
                + alpha * prev_eps ** 2
                + gamma * prev_eps ** 2 * neg_mask
                + beta * sigmas ** 2
            )
            var_t = np.maximum(var_t, 1e-12)
            sigmas = np.sqrt(var_t)
            z = rng.standard_t(df=nu, size=n_paths) * std_factor
            eps = sigmas * z
            r = mu + eps
            log_path[:, t] = np.log1p(r)
            sigma_path[:, t] = sigmas
            prev_eps = eps
        cum_paths = np.exp(np.cumsum(log_path, axis=1)) - 1.0
        method = "gjr_garch_t"
    else:
        # Historical bootstrap
        n = len(returns)
        if n < 20:
            return {"available": False, "reason": "Insufficient data"}
        idx = rng.integers(0, n, size=(n_paths, horizon))
        samples = returns[idx]
        log_path = np.log1p(samples)
        cum_paths = np.exp(np.cumsum(log_path, axis=1)) - 1.0
        sigma_path = None
        method = "historical_bootstrap"

    # Percentile bands
    pct_levels = [5, 25, 50, 75, 95]
    percentiles = np.percentile(cum_paths, pct_levels, axis=0)

    # Draw 10 sample paths for display
    sample_paths = cum_paths[rng.choice(n_paths, size=min(10, n_paths), replace=False)]

    # Terminal distribution stats
    terminal = cum_paths[:, -1]
    prob_loss = float(np.mean(terminal < 0))
    prob_loss_10 = float(np.mean(terminal < -0.10))
    prob_loss_20 = float(np.mean(terminal < -0.20))
    prob_gain_10 = float(np.mean(terminal > 0.10))
    prob_gain_20 = float(np.mean(terminal > 0.20))

    return {
        "available": True,
        "method": method,
        "n_paths": n_paths,
        "horizon": horizon,
        "percentiles": {
            f"p{lvl}": _json_series(percentiles[i])
            for i, lvl in enumerate(pct_levels)
        },
        "sample_paths": [_json_series(p) for p in sample_paths],
        "terminal_stats": {
            "mean": _round(float(np.mean(terminal))),
            "median": _round(float(np.median(terminal))),
            "stdev": _round(float(np.std(terminal, ddof=1))),
            "min": _round(float(np.min(terminal))),
            "max": _round(float(np.max(terminal))),
            "prob_loss": _round(prob_loss, 4),
            "prob_loss_10pct": _round(prob_loss_10, 4),
            "prob_loss_20pct": _round(prob_loss_20, 4),
            "prob_gain_10pct": _round(prob_gain_10, 4),
            "prob_gain_20pct": _round(prob_gain_20, 4),
        },
    }
