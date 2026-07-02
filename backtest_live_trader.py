"""
Backtest live_trader.py — Bull_Call_A focus + portfolio combinations.

Data source: Jun 2026 monthly NIFTY options (exp 2026-06-30) via Dhan historical API.
This contract has 50-pt strike intervals and ~360 days of daily OHLC.
It's a monthly (not weekly) contract, so absolute premiums differ from weeklies,
but daily open→open price changes at each strike capture the same delta/gamma exposure.

Trade logic:
  - Enter at day's open, exit next day's open
  - Stop-loss variants: none, -₹500, -₹2500, -₹5000 (using daily high/low)
"""

import os, sys, json, time, datetime, requests
import numpy as np, pandas as pd
from pathlib import Path
from collections import defaultdict

from dotenv import load_dotenv
load_dotenv(Path(__file__).parent / ".env")

ACCESS_TOKEN = os.environ["DHAN_ACCESS_TOKEN"]
CLIENT_ID = os.environ["DHAN_CLIENT_ID"]
BASE = "https://api.dhan.co/v2"
HEADERS = {"access-token": ACCESS_TOKEN, "client-id": CLIENT_ID, "Content-Type": "application/json"}

CACHE_DIR = Path(__file__).parent / "cache_dhan"
CACHE_DIR.mkdir(exist_ok=True)

LOT = 75
CAPITAL = 100_000
SLIPPAGE_PER_LEG = 1.0

STRATEGIES = {
    "Bull_Call_A": [
        {"side": 1,  "type": "CE", "offset": -200, "lots": 1},
        {"side": -1, "type": "CE", "offset": 0,     "lots": 1},
    ],
    "Bull_Call_B": [
        {"side": 1,  "type": "CE", "offset": -300, "lots": 1},
        {"side": -1, "type": "CE", "offset": 0,     "lots": 1},
    ],
    "Bear_Call": [
        {"side": -1, "type": "CE", "offset": 100,  "lots": 1},
        {"side": 1,  "type": "CE", "offset": 300,  "lots": 1},
    ],
}


def api_post(endpoint, payload, retries=3):
    for attempt in range(retries):
        try:
            resp = requests.post(f"{BASE}{endpoint}", headers=HEADERS, json=payload, timeout=30)
            if resp.status_code == 429:
                time.sleep(5 * (attempt + 1))
                continue
            if resp.status_code == 401:
                print("AUTH FAILED — regenerate Dhan token"); sys.exit(1)
            if resp.status_code != 200:
                return None
            return resp.json()
        except Exception:
            time.sleep(2)
    return None


def get_historical(sec_id, from_date, to_date):
    cache_file = CACHE_DIR / f"hist_{sec_id}_{from_date}_{to_date}.json"
    if cache_file.exists():
        return json.loads(cache_file.read_text())
    data = api_post("/charts/historical", {
        "securityId": str(sec_id), "exchangeSegment": "NSE_FNO",
        "instrument": "OPTIDX", "fromDate": from_date, "toDate": to_date, "expiryCode": 0,
    })
    if data and "open" in data:
        cache_file.write_text(json.dumps(data))
    time.sleep(0.3)
    return data


def round_strike(price, step=50):
    return int(round(price / step) * step)


def main():
    print("=" * 75)
    print("  BACKTEST: Bull_Call_A focus + combinations (Jun30 monthly proxy)")
    print("=" * 75)

    # 1. NIFTY spot
    print("\n1. Loading NIFTY spot...")
    try:
        import yfinance as yf
    except ImportError:
        print("pip install yfinance"); sys.exit(1)

    spot_cache = CACHE_DIR / "nifty_spot_full.csv"
    if spot_cache.exists() and (time.time() - spot_cache.stat().st_mtime) < 86400:
        spot_df = pd.read_csv(spot_cache, parse_dates=["date"])
    else:
        nifty = yf.download("^NSEI", start="2025-01-01", end="2026-06-24", progress=False)
        close_col = ("Close", "^NSEI") if isinstance(nifty.columns, pd.MultiIndex) else "Close"
        open_col = ("Open", "^NSEI") if isinstance(nifty.columns, pd.MultiIndex) else "Open"
        spot_df = pd.DataFrame({
            "date": nifty.index,
            "open": nifty[open_col].values,
            "close": nifty[close_col].values,
        })
        spot_df.to_csv(spot_cache, index=False)
    spot_df = spot_df.set_index("date")
    print(f"   {spot_df.index[0].date()} → {spot_df.index[-1].date()}, {len(spot_df)} days")

    # 2. Get Jun30 monthly option chain (has 50-pt strikes and ~1yr history)
    print("\n2. Loading Jun30 monthly option chain...")
    oc_file = CACHE_DIR / "oc_2026-06-30.json"
    oc = json.loads(oc_file.read_text())
    sec_map = {}
    for strike_key, sdata in oc["data"]["oc"].items():
        strike = int(float(strike_key))
        if "ce" in sdata and sdata["ce"].get("security_id"):
            sec_map[(strike, "CE")] = str(sdata["ce"]["security_id"])
    print(f"   {len(sec_map)} CE contracts")

    # 3. Fetch historical daily OHLC for all strikes in range
    print("\n3. Fetching historical data...")
    spot_range = spot_df["close"].values
    min_strike = round_strike(float(min(spot_range)) - 500)
    max_strike = round_strike(float(max(spot_range)) + 500)
    needed = [(s, "CE") for s in range(min_strike, max_strike + 50, 50) if (s, "CE") in sec_map]
    print(f"   Need {len(needed)} strikes in range {min_strike}-{max_strike}")

    # daily_db: (strike, "CE") -> {date_str: {open, high, low, close}}
    daily_db = {}
    fetched = 0
    for key in needed:
        sec_id = sec_map[key]
        daily_db[key] = {}
        today = datetime.date.today()
        for chunk in range(8):
            chunk_end = today - datetime.timedelta(days=90 * chunk)
            chunk_start = chunk_end - datetime.timedelta(days=89)
            if chunk_end < datetime.date(2025, 1, 1):
                break
            h = get_historical(sec_id, str(chunk_start), str(chunk_end))
            if not h or "open" not in h or len(h["open"]) == 0:
                break
            for j in range(len(h["open"])):
                dt = datetime.datetime.fromtimestamp(h["timestamp"][j]).date()
                dt_str = str(dt)
                if dt_str not in daily_db[key]:
                    daily_db[key][dt_str] = {
                        "open": h["open"][j], "high": h["high"][j],
                        "low": h["low"][j], "close": h["close"][j],
                    }
                    fetched += 1

    print(f"   {fetched} price points across {len(daily_db)} strikes")
    all_dates = set()
    for d in daily_db.values():
        all_dates.update(d.keys())
    all_dates = sorted(all_dates)
    print(f"   Coverage: {all_dates[0]} → {all_dates[-1]} ({len(all_dates)} dates)")

    # 4. Run backtest for each strategy independently
    print("\n4. Running backtests...")

    dates = spot_df.index.tolist()
    # Only use dates where we have option data
    valid_dates = [d for d in dates if str(d.date()) in all_dates]
    print(f"   {len(valid_dates)} dates with both spot and option data")

    # Compute daily P&L for each strategy
    strat_daily = {name: [] for name in STRATEGIES}
    common_dates = []

    for i in range(len(valid_dates) - 1):
        entry_date = valid_dates[i]
        exit_date = valid_dates[i + 1]
        spot = float(spot_df.loc[entry_date, "close"])
        atm = round_strike(spot)
        entry_str = str(entry_date.date())
        exit_str = str(exit_date.date())

        day_ok = True
        day_strat_pnl = {}
        day_strat_worst = {}

        for name, legs in STRATEGIES.items():
            s_pnl = 0.0
            s_worst = 0.0
            legs_ok = True

            for leg in legs:
                strike = atm + leg["offset"]
                key = (strike, "CE")
                entry_data = daily_db.get(key, {}).get(entry_str)
                exit_data = daily_db.get(key, {}).get(exit_str)
                if not entry_data or not exit_data or entry_data["open"] <= 0:
                    legs_ok = False
                    break

                entry_price = entry_data["open"]
                exit_price = exit_data["open"]
                leg_pnl = (exit_price - entry_price) * leg["side"] * leg["lots"] * LOT
                slippage = SLIPPAGE_PER_LEG * leg["lots"] * LOT * 2
                s_pnl += leg_pnl - slippage

                # Worst-case intraday
                if leg["side"] == 1:
                    worst_price = entry_data["low"]
                else:
                    worst_price = entry_data["high"]
                worst_leg = (worst_price - entry_price) * leg["side"] * leg["lots"] * LOT
                s_worst += worst_leg

            if not legs_ok:
                day_ok = False
                break
            day_strat_pnl[name] = s_pnl
            day_strat_worst[name] = s_worst

        if not day_ok:
            continue

        common_dates.append(entry_str)
        for name in STRATEGIES:
            strat_daily[name].append({
                "date": entry_str, "pnl": day_strat_pnl[name],
                "worst_intra": day_strat_worst[name],
            })

    n_days = len(common_dates)
    print(f"   {n_days} complete trading days")

    if n_days == 0:
        print("NO DATA"); return

    # Convert to arrays
    strat_pnl = {}
    strat_worst = {}
    for name in STRATEGIES:
        strat_pnl[name] = np.array([d["pnl"] for d in strat_daily[name]])
        strat_worst[name] = np.array([d["worst_intra"] for d in strat_daily[name]])

    date_labels = common_dates

    # ═══ RESULTS ═══

    # --- Per-strategy metrics ---
    print(f"\n{'='*75}")
    print(f"  PER-STRATEGY RESULTS (no stop-loss)")
    print(f"  {date_labels[0]} → {date_labels[-1]} ({n_days} days)")
    print(f"{'='*75}")

    def metrics(pnl_arr):
        total = pnl_arr.sum()
        mu = pnl_arr.mean() / CAPITAL
        sd = pnl_arr.std() / CAPITAL
        sharpe = np.sqrt(252) * mu / sd if sd > 1e-10 else 0
        cum = CAPITAL + np.cumsum(pnl_arr)
        peak = np.maximum.accumulate(cum)
        dd = (cum - peak).min()
        wins = (pnl_arr > 0).sum()
        losses = (pnl_arr < 0).sum()
        return {
            "total": total, "sharpe": sharpe, "dd": dd,
            "wins": wins, "losses": losses,
            "avg_win": pnl_arr[pnl_arr > 0].mean() if wins else 0,
            "avg_loss": pnl_arr[pnl_arr < 0].mean() if losses else 0,
            "best": pnl_arr.max(), "worst": pnl_arr.min(),
        }

    print(f"\n  {'Strategy':<16} {'Total':>10} {'Sharpe':>8} {'MaxDD':>10} {'Win%':>6} {'Best':>10} {'Worst':>10}")
    print("  " + "─" * 74)
    for name in STRATEGIES:
        m = metrics(strat_pnl[name])
        wr = m["wins"] / (m["wins"] + m["losses"]) * 100
        print(f"  {name:<16} ₹{m['total']:>+9,.0f} {m['sharpe']:>8.2f} ₹{m['dd']:>+9,.0f} {wr:>5.0f}% ₹{m['best']:>+9,.0f} ₹{m['worst']:>+9,.0f}")

    # --- Portfolio combinations ---
    combos = {
        "A only":        ["Bull_Call_A"],
        "A + B":         ["Bull_Call_A", "Bull_Call_B"],
        "A + Bear":      ["Bull_Call_A", "Bear_Call"],
        "A + B + Bear":  ["Bull_Call_A", "Bull_Call_B", "Bear_Call"],
        "B only":        ["Bull_Call_B"],
        "Bear only":     ["Bear_Call"],
    }

    print(f"\n{'='*75}")
    print(f"  PORTFOLIO COMBINATIONS (no stop-loss)")
    print(f"{'='*75}")
    print(f"\n  {'Portfolio':<16} {'Total':>10} {'Sharpe':>8} {'MaxDD':>10} {'DD%':>7} {'Win%':>6} {'Best':>10} {'Worst':>10}")
    print("  " + "─" * 80)
    for label, strats in combos.items():
        port_pnl = sum(strat_pnl[s] for s in strats)
        m = metrics(port_pnl)
        dd_pct = m["dd"] / CAPITAL * 100
        wr = m["wins"] / (m["wins"] + m["losses"]) * 100
        print(f"  {label:<16} ₹{m['total']:>+9,.0f} {m['sharpe']:>8.2f} ₹{m['dd']:>+9,.0f} {dd_pct:>+6.1f}% {wr:>5.0f}% ₹{m['best']:>+9,.0f} ₹{m['worst']:>+9,.0f}")

    # --- Stop-loss analysis on "A only" ---
    print(f"\n{'='*75}")
    print(f"  STOP-LOSS ANALYSIS: Bull_Call_A")
    print(f"{'='*75}")

    a_pnl = strat_pnl["Bull_Call_A"]
    a_worst = strat_worst["Bull_Call_A"]
    n_legs_a = len(STRATEGIES["Bull_Call_A"])

    stop_levels = [None, 500, 1000, 2500, 5000, 10000]
    print(f"\n  {'Stop':>10} {'Total':>10} {'Sharpe':>8} {'MaxDD':>10} {'Stops':>6} {'Win%':>6}")
    print("  " + "─" * 54)

    for stop in stop_levels:
        if stop is None:
            pnl = a_pnl.copy()
            n_stops = 0
        else:
            pnl = np.where(
                a_worst <= -stop,
                -stop - (SLIPPAGE_PER_LEG * n_legs_a * LOT * 2),
                a_pnl,
            )
            n_stops = int((a_worst <= -stop).sum())

        m = metrics(pnl)
        wr = m["wins"] / (m["wins"] + m["losses"]) * 100
        label = "None" if stop is None else f"₹{stop:,}"
        print(f"  {label:>10} ₹{m['total']:>+9,.0f} {m['sharpe']:>8.2f} ₹{m['dd']:>+9,.0f} {n_stops:>6} {wr:>5.0f}%")

    # --- Monthly breakdown: A only, no stop ---
    print(f"\n{'='*75}")
    print(f"  MONTHLY BREAKDOWN: Bull_Call_A (no stop)")
    print(f"{'='*75}")

    df_a = pd.DataFrame({"date": common_dates, "pnl": a_pnl})
    df_a["date"] = pd.to_datetime(df_a["date"])
    df_a["month"] = df_a["date"].dt.to_period("M")
    monthly = df_a.groupby("month").agg(
        days=("pnl", "count"), pnl=("pnl", "sum"),
        best=("pnl", "max"), worst=("pnl", "min"),
    ).reset_index()
    monthly["cum"] = monthly["pnl"].cumsum()

    print(f"\n  {'Month':<10} {'P&L':>10} {'Cumulative':>12} {'Days':>5} {'Best':>10} {'Worst':>10}")
    print("  " + "─" * 62)
    for _, r in monthly.iterrows():
        flag = " ✗" if r["pnl"] < 0 else ""
        print(f"  {str(r['month']):<10} ₹{r['pnl']:>+9,.0f} ₹{r['cum']:>+11,.0f} "
              f"{int(r['days']):>5} ₹{r['best']:>+9,.0f} ₹{r['worst']:>+9,.0f}{flag}")

    # --- Day-by-day trace: A only, last 20 days ---
    print(f"\n{'='*75}")
    print(f"  DAY-BY-DAY: Bull_Call_A (last 20 days, no stop)")
    print(f"{'='*75}")
    print(f"\n  {'Date':<12} {'P&L':>9} {'Cum':>10} {'WorstIntra':>11}")
    print("  " + "─" * 45)
    cum = float(a_pnl[:-20].sum()) if n_days > 20 else 0
    start_idx = max(0, n_days - 20)
    for j in range(start_idx, n_days):
        cum += a_pnl[j]
        print(f"  {date_labels[j]:<12} ₹{a_pnl[j]:>+8,.0f} ₹{cum:>+9,.0f} ₹{a_worst[j]:>+10,.0f}")

    # --- Equity curves ---
    print(f"\n{'='*75}")
    print(f"  EQUITY CURVES (monthly, no stop)")
    print(f"{'='*75}")
    for label, strats in [("A only", ["Bull_Call_A"]), ("A+B+Bear", list(STRATEGIES.keys()))]:
        port = sum(strat_pnl[s] for s in strats)
        df_p = pd.DataFrame({"date": common_dates, "pnl": port})
        df_p["date"] = pd.to_datetime(df_p["date"])
        df_p["month"] = df_p["date"].dt.to_period("M")
        m_eq = df_p.groupby("month")["pnl"].sum().cumsum()
        print(f"\n  {label}:")
        for month, cum_pnl in m_eq.items():
            eq = CAPITAL + cum_pnl
            bar_len = max(0, int((eq - CAPITAL * 0.7) / (CAPITAL * 0.005)))
            bar = "█" * min(bar_len, 50)
            print(f"  {str(month):<10} ₹{eq:>9,.0f} {bar}")


if __name__ == "__main__":
    main()
