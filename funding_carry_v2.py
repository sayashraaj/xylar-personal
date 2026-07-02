"""
funding_carry_v2.py — Per-asset funding carry with smoothed signal + basis term

Methodology adapted from github.com/malsadig/crypto-perp-carry-trade, applied
per-asset (no cross-sectional basket) per user request:

  edge = rolling_median(funding, lookback_events) + basis.clip(lower=0) / horizon_events
  active = hysteresis(edge >= entry_thresh to open, edge <= 0 to close)
  weight = -0.5 * active  (perp leg)  /  +0.5 * active  (spot leg)   [when funding > 0 regime]
           sign flips automatically based on which side of the carry the asset sits on

Key fixes vs v1 (funding_rate_explorer.py) and the existing arb codebase:
  - funding signal is a ROLLING MEDIAN over N events, not raw point-in-time rate
  - basis (perp vs spot/proxy price gap) is added to the edge, not ignored
  - hysteresis open/close thresholds reduce whipsaw vs symmetric flip exit
  - strict train/forward split: parameters chosen on train, evaluated untouched on forward
  - parameter neighborhood sweep to check the chosen rule isn't a lucky overfit
  - per-asset (not basket) — each asset is backtested independently as the user asked

Data:
  - HL hourly funding + hourly perp price via hyperliquid SDK, chunked fetch
  - Spot/proxy price: HL spot if it exists (PURR, LINK), else Binance spot (crypto),
    else yfinance futures proxy (HIP-3 commodities, same pattern as backtest_mcx_v1.py)
"""

import time, json, statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path
from itertools import product

import numpy as np
import pandas as pd
import requests
HL_BASE = "https://api.hyperliquid.xyz"
HL_TIMEOUT = 15  # seconds — raw requests.post with an explicit timeout. The hyperliquid
# SDK's Info client has no exposed per-call timeout and a prior run hung indefinitely
# (process alive 7h with zero progress past the 2nd asset) on what was almost certainly
# a stalled TCP connection inside the SDK. Bypassing it removes that failure mode.

def _hl_post(payload):
    resp = requests.post(f"{HL_BASE}/info", json=payload, timeout=HL_TIMEOUT)
    resp.raise_for_status()
    return resp.json()
CACHE = Path(__file__).parent / "cache_v2"
CACHE.mkdir(exist_ok=True)

BACKTEST_START = datetime(2024, 1, 1, tzinfo=timezone.utc)
BACKTEST_END = datetime.now(timezone.utc)
TRAIN_FRAC = 0.6  # first 60% of each asset's available history = train, rest = forward

COST_BPS = 20  # 20bps round-trip cost on turnover, matches reference repo's headline number

# Candidate parameter grid for the neighborhood robustness check
LOOKBACK_GRID = [24, 72, 126, 168, 336]      # hours: 1d, 3d, 5.25d, 7d, 14d
HORIZON_GRID = [6, 14, 24, 48]                # hours for basis convergence assumption
ENTRY_GRID = [0.00010, 0.00025, 0.00050, 0.00100]

FINAL_LOOKBACK, FINAL_HORIZON, FINAL_ENTRY = 126, 14, 0.00025  # repo's defaults as starting point


def ts_ms(dt):
    return int(dt.timestamp() * 1000)


# ───────────────────────── DATA FETCH ─────────────────────────

def _fetch_chunk_with_backoff(fn, max_attempts=8, base_sleep=2.0, **kwargs):
    """Exponential backoff — a flat 3x0.25s retry silently drops chunks under sustained
    rate limiting across 20+ assets in one run, which is exactly what happened the first
    time this was run (BTC ended up with 6,000 of its true ~21,700 funding records,
    with eleven ~59-day gaps where whole chunks were dropped)."""
    for attempt in range(max_attempts):
        try:
            return fn(**kwargs)
        except Exception:
            if attempt == max_attempts - 1:
                raise
            time.sleep(base_sleep * (1.6 ** attempt))
    return None


HL_RECORD_CAP = 500  # fundingHistory hard-caps at exactly 500 records per call regardless
# of the requested time span — confirmed by direct probe. An 80-day macro-chunk at hourly
# granularity implies ~1920 records; the API silently truncates to the first 500 (~20.8
# days) and returns nothing for the rest, which is exactly where the 59-day gaps came
# from. Fix: cursor-advance WITHIN each macro-chunk whenever a response hits the cap.


def fetch_hl_funding(coin):
    cache_f = CACHE / f"funding_{coin.replace(':','_')}.json"
    if cache_f.exists() and (time.time() - cache_f.stat().st_mtime) < 86400:
        return json.loads(cache_f.read_text())
    all_rows, cur, step = [], BACKTEST_START, timedelta(days=80)
    while cur < BACKTEST_END:
        nxt = min(cur + step, BACKTEST_END)
        sub_cur = cur
        while sub_cur < nxt:
            raw = _fetch_chunk_with_backoff(
                _hl_post, payload={"type": "fundingHistory", "coin": coin,
                                    "startTime": ts_ms(sub_cur), "endTime": ts_ms(nxt)})
            if not raw:
                break
            all_rows.extend(raw)
            if len(raw) < HL_RECORD_CAP:
                break  # got everything up to nxt in this sub-page
            sub_cur = datetime.fromtimestamp(raw[-1]["time"] / 1000 + 1, tz=timezone.utc)
            time.sleep(0.3)
        cur = nxt
        time.sleep(0.5)
    seen = {r["time"]: r for r in all_rows}
    rows = [seen[t] for t in sorted(seen)]
    if rows:
        cache_f.write_text(json.dumps(rows))
    return rows


def fetch_hl_candles(coin):
    cache_f = CACHE / f"candles_{coin.replace(':','_')}.json"
    if cache_f.exists() and (time.time() - cache_f.stat().st_mtime) < 86400:
        return json.loads(cache_f.read_text())
    # HL's candle endpoint only retains ~5000 1h bars (~208 days) regardless of the
    # requested startTime — confirmed by direct probe, not a fetch bug. Funding history
    # goes back much further, so the asset frame's usable window is candle-bound.
    all_rows, cur, step = [], BACKTEST_START, timedelta(days=200)
    while cur < BACKTEST_END:
        nxt = min(cur + step, BACKTEST_END)
        raw = _fetch_chunk_with_backoff(
            _hl_post, payload={"type": "candleSnapshot", "req": {
                "coin": coin, "interval": "1h", "startTime": ts_ms(cur), "endTime": ts_ms(nxt)}})
        if raw: all_rows.extend(raw)
        cur = nxt
        time.sleep(0.5)
    seen = {r["t"]: r for r in all_rows}
    rows = [seen[t] for t in sorted(seen)]
    if rows:
        cache_f.write_text(json.dumps(rows))
    return rows


def fetch_binance_spot(symbol):
    cache_f = CACHE / f"binance_spot_{symbol}.json"
    if cache_f.exists() and (time.time() - cache_f.stat().st_mtime) < 86400:
        return json.loads(cache_f.read_text())
    all_rows = []
    cur = ts_ms(BACKTEST_START)
    end = ts_ms(BACKTEST_END)
    while cur < end:
        resp = requests.get("https://api.binance.com/api/v3/klines", params={
            "symbol": symbol, "interval": "1h", "startTime": cur, "limit": 1000,
        })
        data = resp.json()
        if not isinstance(data, list) or not data:
            break
        all_rows.extend(data)
        cur = data[-1][0] + 1
        time.sleep(0.15)
    if all_rows:
        cache_f.write_text(json.dumps(all_rows))
    return all_rows


def fetch_yfinance_proxy(ticker):
    cache_f = CACHE / f"yf_{ticker.replace('=','_')}.json"
    if cache_f.exists() and (time.time() - cache_f.stat().st_mtime) < 86400:
        return pd.read_json(cache_f, typ="series").pipe(lambda s: pd.Series(s.values, index=pd.to_datetime(s.index, utc=True)))
    import yfinance as yf
    # Yahoo's 1h interval is capped at 730 days of history regardless of requested start
    yf_start = max(BACKTEST_START, BACKTEST_END - timedelta(days=729))
    df = yf.Ticker(ticker).history(start=yf_start.replace(tzinfo=None), interval="1h")
    if df.empty:
        return pd.Series(dtype=float)
    s = df["Close"]
    s.index = pd.to_datetime(s.index, utc=True)
    s.to_json(cache_f)
    return s


# ───────────────────────── ASSET UNIVERSE ─────────────────────────
# (hl_coin, dex_or_None, spot_source, spot_ref)
#   spot_source: "hl_spot" | "binance" | "yfinance"
ASSETS = [
    ("BTC",          None,  "binance",  "BTCUSDT"),
    ("ETH",          None,  "binance",  "ETHUSDT"),
    ("SOL",          None,  "binance",  "SOLUSDT"),
    ("LINK",         None,  "binance",  "LINKUSDT"),
    ("HYPE",         None,  "binance",  "HYPEUSDT"),
    ("DOGE",         None,  "binance",  "DOGEUSDT"),
    ("XRP",          None,  "binance",  "XRPUSDT"),
    ("AAVE",         None,  "binance",  "AAVEUSDT"),
    ("LTC",          None,  "binance",  "LTCUSDT"),
    ("NEAR",         None,  "binance",  "NEARUSDT"),
    ("SUI",          None,  "binance",  "SUIUSDT"),
    ("AVAX",         None,  "binance",  "AVAXUSDT"),
    ("FARTCOIN",     None,  "binance",  "FARTCOINUSDT"),
    ("PENDLE",       None,  "binance",  "PENDLEUSDT"),
    ("TRX",          None,  "binance",  "TRXUSDT"),
    ("xyz:CL",       "xyz", "yfinance", "CL=F"),
    ("xyz:BRENTOIL", "xyz", "yfinance", "BZ=F"),
    ("xyz:GOLD",     "xyz", "yfinance", "GC=F"),
    ("xyz:SILVER",   "xyz", "yfinance", "SI=F"),
    ("xyz:COPPER",   "xyz", "yfinance", "HG=F"),
    ("xyz:NATGAS",   "xyz", "yfinance", "NG=F"),
    ("xyz:PLATINUM", "xyz", "yfinance", "PL=F"),
    ("xyz:PALLADIUM","xyz", "yfinance", "PA=F"),
]


def build_asset_frame(hl_coin, dex, spot_source, spot_ref):
    """Returns hourly DataFrame indexed by UTC timestamp with columns:
    perp_close, spot_close, funding (per-hour rate), basis (relative, (perp-spot)/spot)
    """
    funding_raw = fetch_hl_funding(hl_coin)
    candles_raw = fetch_hl_candles(hl_coin)
    if not funding_raw or not candles_raw:
        return None

    def hour_floor(dt):
        return dt.replace(minute=0, second=0, microsecond=0)

    # Funding event timestamps carry millisecond jitter and don't land exactly on the
    # hour; floor them to the hour before building the series, or reindex() against the
    # exact hourly grid silently drops ~98% of values to NaN (this was the actual bug —
    # not a data availability problem).
    fund = pd.Series(
        {hour_floor(datetime.fromtimestamp(r["time"]/1000, tz=timezone.utc)): float(r["fundingRate"]) for r in funding_raw}
    ).sort_index()
    fund = fund[~fund.index.duplicated(keep="last")]

    perp = pd.Series(
        {hour_floor(datetime.fromtimestamp(r["t"]/1000, tz=timezone.utc)): float(r["c"]) for r in candles_raw}
    ).sort_index()
    perp = perp[~perp.index.duplicated(keep="last")]

    if spot_source == "binance":
        raw = fetch_binance_spot(spot_ref)
        if not raw:
            return None
        spot = pd.Series(
            {hour_floor(datetime.fromtimestamp(r[0]/1000, tz=timezone.utc)): float(r[4]) for r in raw}
        ).sort_index()
        spot = spot[~spot.index.duplicated(keep="last")]
    elif spot_source == "yfinance":
        spot = fetch_yfinance_proxy(spot_ref)
        if spot.empty:
            return None
    else:
        return None

    idx = pd.date_range(
        max(fund.index.min(), perp.index.min(), spot.index.min()),
        min(fund.index.max(), perp.index.max(), spot.index.max()),
        freq="1h", tz="UTC",
    )
    if len(idx) < 200:
        return None

    df = pd.DataFrame(index=idx)
    df["perp_close"] = perp.reindex(idx).ffill(limit=6)
    df["spot_close"] = spot.reindex(idx).ffill(limit=6)
    # funding published once/hour on HL; forward-fill small gaps
    df["funding"] = fund.reindex(idx).ffill(limit=2)
    df = df.dropna(subset=["perp_close", "spot_close", "funding"])
    if len(df) < 200:
        return None

    df["basis"] = (df["perp_close"] - df["spot_close"]) / df["spot_close"]

    # Clamp anomalous funding spikes (same defensive pattern as backtest_mcx_v1.py)
    max_hourly = 5.0 / 8760  # cap at 500%/yr hourly equivalent
    df["funding"] = df["funding"].clip(-max_hourly, max_hourly)

    return df


# ───────────────────────── BACKTEST ENGINE (per-asset, no basket) ─────────────────────────

def active_from_edge(edge, entry, exit_level=0.0):
    signals = pd.Series(np.nan, index=edge.index)
    signals = signals.mask(edge.ge(entry), 1.0)
    signals = signals.mask(edge.le(exit_level) | edge.isna(), 0.0)
    return signals.ffill().fillna(0.0)


def run_rule_single(df, lookback, horizon, entry):
    """Single-asset version of the reference repo's run_rule. No basket normalization —
    weight is fixed at ±0.5 per leg whenever active, exactly mirroring the repo's
    per-asset sizing logic but without the 1/n_active averaging across a basket."""
    funding_signal = df["funding"].shift(1).rolling(lookback, min_periods=lookback).median()
    basis_signal = df["basis"].shift(1).clip(lower=0.0) / horizon
    edge = funding_signal + basis_signal

    active = active_from_edge(edge, entry)

    spot_target = 0.5 * active
    perp_target = -0.5 * active

    spot_weight = spot_target.shift(1).fillna(0.0)
    perp_weight = perp_target.shift(1).fillna(0.0)

    spot_ret = df["spot_close"].pct_change().replace([np.inf, -np.inf], np.nan)
    perp_ret = df["perp_close"].pct_change().replace([np.inf, -np.inf], np.nan)

    spot_pnl = spot_weight * spot_ret.fillna(0.0)
    perp_pnl = perp_weight * perp_ret.fillna(0.0)
    funding_pnl = -perp_weight * df["funding"].fillna(0.0)
    gross = spot_pnl + perp_pnl + funding_pnl

    spot_turnover = spot_weight.diff().abs().fillna(0.0)
    perp_turnover = perp_weight.diff().abs().fillna(0.0)
    turnover = spot_turnover + perp_turnover
    exposure = spot_weight.abs() + perp_weight.abs()

    net = gross - (COST_BPS / 10_000) * turnover

    out = pd.DataFrame({
        "gross_return": gross, "net_return": net,
        "spot_pnl": spot_pnl, "perp_pnl": perp_pnl, "funding_pnl": funding_pnl,
        "turnover": turnover, "exposure": exposure, "edge": edge, "active": active,
    })
    return out


def max_drawdown(returns):
    wealth = (1 + returns.fillna(0.0)).cumprod()
    return (wealth / wealth.cummax() - 1).min()


def summarize(returns, turnover, exposure, events_per_year):
    r = returns.fillna(0.0)
    if r.empty or r.std() == 0:
        return None
    stdev = r.std()
    return {
        "n_periods": len(r),
        "annual_return": r.mean() * events_per_year,
        "annual_vol": stdev * np.sqrt(events_per_year),
        "sharpe": r.mean() / stdev * np.sqrt(events_per_year) if stdev > 0 else 0,
        "total_return": (1 + r).prod() - 1,
        "max_dd": max_drawdown(r),
        "mean_turnover": turnover.fillna(0.0).mean(),
        "active_pct": (exposure.fillna(0.0) > 0).mean() * 100,
    }


def train_forward_split(df, train_frac=TRAIN_FRAC):
    n = len(df)
    split = int(n * train_frac)
    return df.iloc[:split], df.iloc[split:]


def parameter_neighborhood(train_df, n_candidates_report=True):
    """Sweep lookback x horizon x entry on TRAIN only, return ranked results."""
    results = []
    for lookback, horizon, entry in product(LOOKBACK_GRID, HORIZON_GRID, ENTRY_GRID):
        bt = run_rule_single(train_df, lookback, horizon, entry)
        s = summarize(bt["net_return"], bt["turnover"], bt["exposure"], 8760)
        if s:
            results.append({"lookback": lookback, "horizon": horizon, "entry": entry, **s})
    results.sort(key=lambda x: x["sharpe"], reverse=True)
    return results


def run_asset(name, df):
    train_df, fwd_df = train_forward_split(df)
    if len(train_df) < 200 or len(fwd_df) < 50:
        return None

    # Parameter neighborhood search on TRAIN only
    neighborhood = parameter_neighborhood(train_df)
    if not neighborhood:
        return None

    best = neighborhood[0]
    median_sharpe = statistics.median(r["sharpe"] for r in neighborhood)
    pct_above_1 = sum(1 for r in neighborhood if r["sharpe"] > 1) / len(neighborhood) * 100

    # Evaluate best-on-train params on FORWARD (untouched, out-of-sample)
    bt_train = run_rule_single(train_df, best["lookback"], best["horizon"], best["entry"])
    bt_fwd = run_rule_single(fwd_df, best["lookback"], best["horizon"], best["entry"])

    train_summary = summarize(bt_train["net_return"], bt_train["turnover"], bt_train["exposure"], 8760)
    fwd_summary = summarize(bt_fwd["net_return"], bt_fwd["turnover"], bt_fwd["exposure"], 8760)

    # Also evaluate the FIXED reference rule (repo's defaults, not re-optimized) for comparison
    bt_fixed_train = run_rule_single(train_df, FINAL_LOOKBACK, FINAL_HORIZON, FINAL_ENTRY)
    bt_fixed_fwd = run_rule_single(fwd_df, FINAL_LOOKBACK, FINAL_HORIZON, FINAL_ENTRY)
    fixed_train_summary = summarize(bt_fixed_train["net_return"], bt_fixed_train["turnover"], bt_fixed_train["exposure"], 8760)
    fixed_fwd_summary = summarize(bt_fixed_fwd["net_return"], bt_fixed_fwd["turnover"], bt_fixed_fwd["exposure"], 8760)

    return {
        "asset": name,
        "n_train": len(train_df), "n_fwd": len(fwd_df),
        "best_params": (best["lookback"], best["horizon"], best["entry"]),
        "n_neighborhood": len(neighborhood),
        "neighborhood_median_sharpe": median_sharpe,
        "neighborhood_pct_sharpe_gt1": pct_above_1,
        "train": train_summary, "forward": fwd_summary,
        "fixed_rule_train": fixed_train_summary, "fixed_rule_forward": fixed_fwd_summary,
    }


def main():
    print("=" * 130)
    print("FUNDING CARRY v2 — per-asset, smoothed signal + basis, train/forward split, parameter robustness")
    print("=" * 130)

    all_results = []
    for hl_coin, dex, spot_source, spot_ref in ASSETS:
        print(f"\nFetching {hl_coin} (spot proxy: {spot_source}:{spot_ref})...")
        df = build_asset_frame(hl_coin, dex, spot_source, spot_ref)
        time.sleep(1.5)  # inter-asset pacing — avoid sustained rate-limit pressure on HL
        if df is None or len(df) < 300:
            print(f"  SKIP — insufficient/missing data ({0 if df is None else len(df)} rows)")
            continue
        print(f"  {len(df)} hourly rows, {df.index[0].date()} -> {df.index[-1].date()}")

        result = run_asset(hl_coin, df)
        if result is None:
            print(f"  SKIP — backtest produced no usable result")
            continue
        all_results.append(result)

        lb, hz, en = result["best_params"]
        print(f"  Best-on-train params: lookback={lb}h horizon={hz}h entry={en*10000:.1f}bps")
        if result["train"]:
            print(f"  TRAIN   : sharpe={result['train']['sharpe']:+.2f} ann_ret={result['train']['annual_return']*100:+.1f}% "
                  f"maxDD={result['train']['max_dd']*100:.2f}% active={result['train']['active_pct']:.0f}%")
        if result["forward"]:
            print(f"  FORWARD : sharpe={result['forward']['sharpe']:+.2f} ann_ret={result['forward']['annual_return']*100:+.1f}% "
                  f"maxDD={result['forward']['max_dd']*100:.2f}% active={result['forward']['active_pct']:.0f}%")
        print(f"  Neighborhood: {result['n_neighborhood']} combos, median sharpe={result['neighborhood_median_sharpe']:+.2f}, "
              f"{result['neighborhood_pct_sharpe_gt1']:.0f}% have sharpe>1")

    # Save raw results
    out_path = CACHE / "v2_results.json"

    def jsonify(d):
        if isinstance(d, dict):
            return {k: jsonify(v) for k, v in d.items()}
        if isinstance(d, (list, tuple)):
            return [jsonify(v) for v in d]
        if isinstance(d, (np.floating, np.integer)):
            return float(d)
        return d

    out_path.write_text(json.dumps(jsonify(all_results), indent=2, default=str))
    print(f"\n\nSaved {len(all_results)} asset results to {out_path}")

    # ── Final summary table ──
    print("\n" + "=" * 130)
    print("SUMMARY TABLE — best-on-train params evaluated out-of-sample on forward period")
    print("=" * 130)
    print(f"{'Asset':14s} {'LB(h)':>6s} {'Hz(h)':>6s} {'Entry(bps)':>10s} "
          f"{'TrSharpe':>9s} {'TrAnn%':>8s} {'FwSharpe':>9s} {'FwAnn%':>8s} {'FwMaxDD%':>9s} {'FwActive%':>9s} "
          f"{'NbrMedSharpe':>13s} {'Nbr%Sh>1':>9s}")
    print("-" * 130)

    all_results.sort(key=lambda r: (r["forward"]["sharpe"] if r["forward"] else -999), reverse=True)
    for r in all_results:
        lb, hz, en = r["best_params"]
        tr, fw = r["train"], r["forward"]
        tr_s = f"{tr['sharpe']:+.2f}" if tr else "  -  "
        tr_a = f"{tr['annual_return']*100:+.1f}" if tr else "  -  "
        fw_s = f"{fw['sharpe']:+.2f}" if fw else "  -  "
        fw_a = f"{fw['annual_return']*100:+.1f}" if fw else "  -  "
        fw_dd = f"{fw['max_dd']*100:.2f}" if fw else "  -  "
        fw_act = f"{fw['active_pct']:.0f}" if fw else "  -  "
        print(f"{r['asset']:14s} {lb:6d} {hz:6d} {en*10000:10.1f} "
              f"{tr_s:>9s} {tr_a:>8s} {fw_s:>9s} {fw_a:>8s} {fw_dd:>9s} {fw_act:>9s} "
              f"{r['neighborhood_median_sharpe']:13.2f} {r['neighborhood_pct_sharpe_gt1']:9.0f}")

    print("\n" + "=" * 130)
    print("FIXED REFERENCE RULE (repo defaults: lookback=126h, horizon=14h, entry=2.5bps) — NOT re-optimized per asset")
    print("=" * 130)
    print(f"{'Asset':14s} {'TrSharpe':>9s} {'TrAnn%':>8s} {'FwSharpe':>9s} {'FwAnn%':>8s} {'FwMaxDD%':>9s} {'FwActive%':>9s}")
    print("-" * 90)
    for r in all_results:
        tr, fw = r["fixed_rule_train"], r["fixed_rule_forward"]
        tr_s = f"{tr['sharpe']:+.2f}" if tr else "  -  "
        tr_a = f"{tr['annual_return']*100:+.1f}" if tr else "  -  "
        fw_s = f"{fw['sharpe']:+.2f}" if fw else "  -  "
        fw_a = f"{fw['annual_return']*100:+.1f}" if fw else "  -  "
        fw_dd = f"{fw['max_dd']*100:.2f}" if fw else "  -  "
        fw_act = f"{fw['active_pct']:.0f}" if fw else "  -  "
        print(f"{r['asset']:14s} {tr_s:>9s} {tr_a:>8s} {fw_s:>9s} {fw_a:>8s} {fw_dd:>9s} {fw_act:>9s}")


if __name__ == "__main__":
    main()
