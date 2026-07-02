"""
Backtest Portfolio_1 using REAL Dhan historical options data.
Uses long-dated monthly contracts that have 6-12 months of trading history.

Strategy: enter at day open, exit next day close. EW across 5 strategies.
"""

import os, sys, json, time, datetime, calendar, requests
import numpy as np, pandas as pd
from pathlib import Path
from collections import defaultdict

ACCESS_TOKEN = "eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzUxMiJ9.eyJpc3MiOiJkaGFuIiwicGFydG5lcklkIjoiIiwiZXhwIjoxNzgyMTUzMTkxLCJpYXQiOjE3ODIwNjY3OTEsInRva2VuQ29uc3VtZXJUeXBlIjoiU0VMRiIsIndlYmhvb2tVcmwiOiIiLCJkaGFuQ2xpZW50SWQiOiIxMTEyMjI3ODMxIn0.-u95FvAkovo5oAyVzRi3dJZKBvruzamrdPgJmLcbbUtBfRwuegcduix1RML-uIZmVUBVBttES5yYGCy_X_J3Rw"
CLIENT_ID = "1112227831"
BASE = "https://api.dhan.co/v2"
HEADERS = {"access-token": ACCESS_TOKEN, "client-id": CLIENT_ID, "Content-Type": "application/json"}

CACHE_DIR = Path(__file__).parent / "cache_dhan"
CACHE_DIR.mkdir(exist_ok=True)
RESULTS_DIR = Path(__file__).parent / "results_v7"
RESULTS_DIR.mkdir(exist_ok=True)

LOT = 75
CAPITAL = 150_000


def api_post(endpoint, payload, retries=3):
    for attempt in range(retries):
        try:
            resp = requests.post(f"{BASE}{endpoint}", headers=HEADERS, json=payload, timeout=30)
            if resp.status_code == 429:
                print(f"    Rate limited, waiting {5*(attempt+1)}s...")
                time.sleep(5 * (attempt + 1))
                continue
            if resp.status_code != 200:
                return None
            return resp.json()
        except Exception as e:
            time.sleep(2)
    return None


def get_historical(sec_id, from_date, to_date):
    cache_file = CACHE_DIR / f"hist_{sec_id}_{from_date}_{to_date}.json"
    if cache_file.exists():
        return json.loads(cache_file.read_text())
    data = api_post("/charts/historical", {
        "securityId": str(sec_id),
        "exchangeSegment": "NSE_FNO",
        "instrument": "OPTIDX",
        "fromDate": from_date,
        "toDate": to_date,
        "expiryCode": 0,
    })
    if data and "open" in data:
        cache_file.write_text(json.dumps(data))
    time.sleep(0.5)
    return data


def get_option_chain(expiry):
    cache_file = CACHE_DIR / f"oc_{expiry}.json"
    if cache_file.exists():
        return json.loads(cache_file.read_text())
    data = api_post("/optionchain", {
        "UnderlyingScrip": 13, "UnderlyingSeg": "IDX_I", "Expiry": expiry,
    })
    if data and "data" in data:
        cache_file.write_text(json.dumps(data))
    time.sleep(3)
    return data


def get_nifty_spot():
    import yfinance as yf
    cache_file = CACHE_DIR / "nifty_spot3.csv"
    if cache_file.exists():
        mtime = datetime.datetime.fromtimestamp(cache_file.stat().st_mtime)
        if (datetime.datetime.now() - mtime).total_seconds() < 86400:
            df = pd.read_csv(cache_file, parse_dates=["date"])
            return df.set_index("date")["close"]
    nifty = yf.download("^NSEI", start="2025-06-01", end="2026-06-22", progress=False)
    s = nifty[("Close", "^NSEI")]
    df = pd.DataFrame({"date": s.index, "close": s.values})
    df.to_csv(cache_file, index=False)
    return df.set_index("date")["close"]


def round_strike(price, step=50):
    return int(round(price / step) * step)


def main():
    print("=" * 65)
    print("  REAL-DATA BACKTEST (Dhan Historical Options API)")
    print("=" * 65)

    # 1. Get NIFTY spot
    print("\n1. Loading NIFTY spot...")
    spot_series = get_nifty_spot()
    print(f"   {spot_series.index[0].date()} → {spot_series.index[-1].date()}, {len(spot_series)} days")

    # 2. Get available expiries and build sec_id map
    print("\n2. Getting expiry list and option chains...")
    exp_data = api_post("/optionchain/expirylist", {"UnderlyingScrip": 13, "UnderlyingSeg": "IDX_I"})
    expiries = sorted(exp_data["data"]) if exp_data and "data" in exp_data else []
    print(f"   {len(expiries)} expiries: {expiries[:5]}...")
    time.sleep(3)

    # Build map: (strike, opt_type, expiry) -> security_id
    sec_map = {}
    for exp in expiries:
        oc = get_option_chain(exp)
        if not oc or "data" not in oc:
            continue
        for strike_key, sdata in oc["data"].get("oc", {}).items():
            strike = float(strike_key)
            for ot in ["ce", "pe"]:
                if ot in sdata and sdata[ot].get("security_id"):
                    sec_map[(strike, ot.upper(), exp)] = str(sdata[ot]["security_id"])

    print(f"   Mapped {len(sec_map)} contracts across {len(expiries)} expiries")

    # 3. For each strike/type, find which expiry has the most history
    # Strategy: for each (strike, type) pair we need, try to get data
    # from the furthest-out expiry (most history) first
    print("\n3. Pre-fetching historical data for key strikes...")

    # We need strikes around ATM (±500 range, 50-pt intervals)
    # and CE/PE for each
    spot_range = spot_series.values
    min_atm = round_strike(min(spot_range) - 500)
    max_atm = round_strike(max(spot_range) + 500)
    needed_strikes = list(range(min_atm, max_atm + 50, 50))
    print(f"   Strike range: {min_atm} - {max_atm} ({len(needed_strikes)} strikes)")

    # For each needed strike, find the best expiry (furthest out with data)
    # and fetch its full history in 90-day chunks
    # key: (strike, type, expiry) -> {date -> {open, close}}
    price_db = {}  # (strike, type) -> {date_str -> {open, close}}

    # Use monthly expiries 3-12 months out — these have the most history
    # (e.g., Dec 2026 contract has data from Jun 2025)
    # Avoid very far-dated (2028+) which have sparse strikes and recent-only data
    today = datetime.date.today()
    monthly_expiries = [
        e for e in expiries
        if datetime.date.fromisoformat(e) > today
        and datetime.date.fromisoformat(e) < today + datetime.timedelta(days=550)
    ]
    far_expiries = sorted(monthly_expiries, reverse=True)
    print(f"   Using expiries for history: {far_expiries}")

    total_fetched = 0
    for exp in far_expiries:
        for strike in needed_strikes:
            for ot in ["CE", "PE"]:
                sec_id = sec_map.get((float(strike), ot, exp))
                if not sec_id:
                    continue

                key = (strike, ot)
                if key not in price_db:
                    price_db[key] = {}

                # Fetch in 90-day chunks going back
                end = datetime.date.today()
                for chunk in range(8):  # up to ~2 years back
                    chunk_end = end - datetime.timedelta(days=90 * chunk)
                    chunk_start = chunk_end - datetime.timedelta(days=89)
                    if chunk_end < datetime.date(2025, 6, 1):
                        break

                    h = get_historical(sec_id, str(chunk_start), str(chunk_end))
                    if not h or "open" not in h or len(h["open"]) == 0:
                        break

                    for j in range(len(h["open"])):
                        dt = datetime.datetime.fromtimestamp(h["timestamp"][j]).date()
                        dt_str = str(dt)
                        # Only store if we don't already have data for this date
                        # (closer expiry data is more representative of weekly behavior,
                        #  but we take whatever we can get)
                        if dt_str not in price_db[key]:
                            price_db[key][dt_str] = {
                                "open": h["open"][j],
                                "close": h["close"][j],
                                "volume": h["volume"][j],
                            }
                            total_fetched += 1

        if total_fetched > 0 and total_fetched % 500 == 0:
            print(f"   Fetched {total_fetched} price points so far...")

    print(f"   Total price points: {total_fetched}")

    # Check coverage
    dates_with_data = set()
    for key, ddata in price_db.items():
        dates_with_data.update(ddata.keys())
    dates_with_data = sorted(dates_with_data)
    print(f"   Date coverage: {dates_with_data[0] if dates_with_data else 'N/A'} → "
          f"{dates_with_data[-1] if dates_with_data else 'N/A'} ({len(dates_with_data)} dates)")

    # 4. Run backtest
    print("\n4. Running backtest...")

    strategies = [
        {"name": "Short_Straddle", "legs": [
            {"side": -1, "type": "CE", "offset": 0, "lots": 1},
            {"side": -1, "type": "PE", "offset": 0, "lots": 1},
        ]},
        {"name": "Call_Ratio", "legs": [
            {"side": 1,  "type": "CE", "offset": -300, "lots": 2},
            {"side": -1, "type": "CE", "offset": -100, "lots": 1},
        ]},
        {"name": "Put_Ratio_A", "legs": [
            {"side": -1, "type": "PE", "offset": 0,   "lots": 3},
            {"side": 1,  "type": "PE", "offset": 200, "lots": 2},
        ]},
        {"name": "Put_Ratio_B", "legs": [
            {"side": -1, "type": "PE", "offset": 0,   "lots": 3},
            {"side": 1,  "type": "PE", "offset": 300, "lots": 2},
        ]},
        {"name": "Short_35D_Put", "legs": [
            {"side": -1, "type": "PE", "offset": 300, "lots": 1},
        ]},
    ]

    dates = spot_series.index.tolist()
    results = []

    for i in range(len(dates) - 1):
        today = dates[i]
        tomorrow = dates[i + 1]
        spot = float(spot_series.iloc[i])
        atm = round_strike(spot)
        today_str = str(today.date())
        tomorrow_str = str(tomorrow.date())

        day_pnl = 0.0
        strat_pnls = {}
        day_ok = True

        for strat in strategies:
            s_pnl = 0.0
            legs_ok = True

            for leg in strat["legs"]:
                if leg["type"] == "PE":
                    strike = atm - leg["offset"]
                else:
                    strike = atm + leg["offset"]

                key = (strike, leg["type"])
                today_data = price_db.get(key, {}).get(today_str)
                tomorrow_data = price_db.get(key, {}).get(tomorrow_str)

                if not today_data or not tomorrow_data:
                    legs_ok = False
                    continue

                if today_data["open"] <= 0 or tomorrow_data["close"] <= 0:
                    legs_ok = False
                    continue

                entry = today_data["open"]
                exit_ = tomorrow_data["close"]
                leg_pnl = (exit_ - entry) * leg["side"] * leg["lots"] * LOT
                s_pnl += leg_pnl

            if not legs_ok:
                day_ok = False

            strat_pnls[strat["name"]] = s_pnl
            day_pnl += s_pnl / len(strategies)

        results.append({
            "date": today_str, "spot": spot, "pnl": day_pnl, "ok": day_ok,
            **{f"pnl_{k}": v for k, v in strat_pnls.items()},
        })

    # 5. Results
    df = pd.DataFrame(results)
    df["date"] = pd.to_datetime(df["date"])

    # Filter to days with data
    df_ok = df[df["ok"]].copy()
    df.to_csv(RESULTS_DIR / "dhan_backtest.csv", index=False)

    if len(df_ok) == 0:
        print("\n  NO DATA — could not match any contracts to trading days.")
        print("  This likely means the available contract expiries don't overlap")
        print("  with the trading period, or strikes are out of range.")
        # Debug
        print(f"\n  Debug: spot range = {spot_series.min():.0f} - {spot_series.max():.0f}")
        print(f"  Debug: ATM range = {round_strike(spot_series.min())} - {round_strike(spot_series.max())}")
        sample_key = list(price_db.keys())[:5] if price_db else []
        print(f"  Debug: sample price_db keys = {sample_key}")
        for k in sample_key:
            sample_dates = list(price_db[k].keys())[:3]
            print(f"    {k}: {sample_dates}")
        return

    total_pnl = df_ok["pnl"].sum()
    n_days = len(df_ok)

    rets = df_ok["pnl"].values / CAPITAL
    mu = rets.mean(); sd = rets.std()
    sharpe = np.sqrt(252) * mu / sd if sd > 1e-10 else 0

    cum_eq = CAPITAL + df_ok["pnl"].cumsum().values
    peak = np.maximum.accumulate(cum_eq)
    dd = cum_eq - peak

    wins = (df_ok["pnl"] > 100).sum()
    losses = (df_ok["pnl"] < -100).sum()
    avg_win = df_ok[df_ok["pnl"] > 100]["pnl"].mean() if wins > 0 else 0
    avg_loss = df_ok[df_ok["pnl"] < -100]["pnl"].mean() if losses > 0 else 0

    print(f"\n{'='*65}")
    print(f"  RESULTS — REAL DHAN OPTION PRICES")
    print(f"{'='*65}")
    print(f"""
  Period:              {df_ok['date'].iloc[0].date()} → {df_ok['date'].iloc[-1].date()}
  Capital (margin):    ₹{CAPITAL:,}

  TOTAL EARNED:        ₹{total_pnl:,.0f}
  RETURN ON CAPITAL:   {total_pnl/CAPITAL*100:.1f}%
  SHARPE RATIO:        {sharpe:.2f}

  Trading days (with data): {n_days}
  Total trading days:       {len(df)}

  Winning days:        {wins} ({wins/n_days*100:.0f}%)
  Losing days:         {losses} ({losses/n_days*100:.0f}%)
  Avg win:             ₹{avg_win:+,.0f}
  Avg loss:            ₹{avg_loss:+,.0f}

  Max drawdown:        ₹{dd.min():,.0f} ({dd.min()/CAPITAL*100:.1f}%)
  Best day:            ₹{df_ok['pnl'].max():,.0f}
  Worst day:           ₹{df_ok['pnl'].min():,.0f}
""")

    # Monthly
    df_ok = df_ok.copy()
    df_ok["month"] = df_ok["date"].dt.to_period("M")
    monthly = df_ok.groupby("month").agg(
        days=("pnl", "count"), pnl=("pnl", "sum"),
        best=("pnl", "max"), worst=("pnl", "min"),
    ).reset_index()
    monthly["cum"] = monthly["pnl"].cumsum()

    print(f"  {'Month':<10} {'P&L':>10} {'Cumulative':>12} {'Days':>5} {'Best':>10} {'Worst':>10}")
    print("  " + "─" * 62)
    for _, row in monthly.iterrows():
        flag = " ✗" if row["pnl"] < 0 else ""
        print(f"  {str(row['month']):<10} ₹{row['pnl']:>+9,.0f} ₹{row['cum']:>+11,.0f} "
              f"{int(row['days']):>5} ₹{row['best']:>+9,.0f} ₹{row['worst']:>+9,.0f}{flag}")

    # Per strategy
    strat_cols = [c for c in df_ok.columns if c.startswith("pnl_")]
    print(f"\n  {'Strategy':<22} {'P&L':>12} {'Per Day':>10}")
    print("  " + "─" * 46)
    for col in strat_cols:
        name = col.replace("pnl_", "")
        total = df_ok[col].sum()
        per_day = total / n_days
        print(f"  {name:<22} ₹{total:>+11,.0f} ₹{per_day:>+9,.0f}")

    # Scale
    print(f"""
  ─── SCALE IT ──────────────────────────────────
  {'Capital':>12} {'You Earn':>12} {'Return%':>9}
  {'─'*36}""")
    for cap in [100_000, 150_000, 250_000, 500_000]:
        earn = total_pnl * (cap / CAPITAL)
        print(f"  ₹{cap:>10,} ₹{earn:>+11,.0f} {earn/cap*100:>+8.1f}%")


if __name__ == "__main__":
    main()
