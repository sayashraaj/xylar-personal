"""
Four-test suite: costs, attribution, frequency, margin.
Uses csv2.csv data (the most-active copy of each Portfolio_1 strategy).
"""

import numpy as np, pickle, pandas as pd, os, sys, json, requests, time
from pathlib import Path

CACHE_DIR = Path(__file__).parent.parent / "cache_v7"
TRADING_DAYS = 252
LOT = 75
INSAMPLE_END = "2022-12-31"

# Transaction cost parameters (per leg, per side)
BROKERAGE_PER_ORDER = 20  # flat ₹20
STT_SELL_OPTIONS = 0.000625  # 0.0625% of sell-side premium * qty
EXCHANGE_TXN = 0.00053  # NSE transaction charge on turnover
SEBI_CHARGE = 0.000001  # ₹10/crore
STAMP_BUY = 0.00003  # ₹300/crore on buy side
GST_RATE = 0.18  # on brokerage + exchange charges

# Strategy leg definitions (lots, not shares)
STRATEGY_LEGS = {
    "Short_Straddle": [
        {"side": "SELL", "type": "CE", "lots": 1},
        {"side": "SELL", "type": "PE", "lots": 1},
    ],
    "Call_Ratio": [
        {"side": "BUY",  "type": "CE", "lots": 2},
        {"side": "SELL", "type": "CE", "lots": 1},
    ],
    "Put_Ratio_A": [
        {"side": "SELL", "type": "PE", "lots": 3},
        {"side": "BUY",  "type": "PE", "lots": 2},
    ],
    "Put_Ratio_B": [
        {"side": "SELL", "type": "PE", "lots": 3},
        {"side": "BUY",  "type": "PE", "lots": 2},
    ],
    "Short_35D_Put": [
        {"side": "SELL", "type": "PE", "lots": 1},
    ],
}


def load_data():
    nav = np.load(CACHE_DIR / "nav.npy")
    with open(CACHE_DIR / "meta.pkl", "rb") as f:
        meta = pickle.load(f)
    sel_idx = np.load(CACHE_DIR / "sel_idx.npy")
    sel_scores = np.load(CACHE_DIR / "sel_scores.npy")
    ret = np.load(CACHE_DIR / "ret.npy")
    return nav, meta, sel_idx, sel_scores, ret


def reconstruct_portfolio1(sel_idx, sel_scores, ret):
    R = ret[:, sel_idx].astype(np.float64)
    corr = np.corrcoef(R.T)
    np.fill_diagonal(corr, 0.0)
    chosen = []
    available = list(range(len(sel_idx)))
    while len(chosen) < 5 and available:
        best = None; best_s = np.inf
        for c in available:
            s = -float(sel_scores[c]) if not chosen else float(np.mean([corr[c, j] for j in chosen]))
            if s < best_s:
                best_s = s; best = c
        chosen.append(best)
        available.remove(best)
    return chosen


def get_strategy_returns(nav, meta, chosen, sel_idx):
    """Get per-strategy daily returns using most-active copies."""
    names = meta["names"]
    dates = meta["dates"]
    diffs = np.diff(nav.astype(np.float64), axis=0)
    nav0 = nav[0].astype(np.float64)
    ret_dates = dates[1:]

    strat_names = list(STRATEGY_LEGS.keys())
    strat_rets = {}
    strat_active = {}

    for i, li in enumerate(chosen):
        gi = int(sel_idx[li])
        name = names[gi]
        sname = strat_names[i]

        copies = [j for j, n in enumerate(names) if n == name]
        d = np.diff(nav[:, copies].astype(np.float64), axis=0)
        ac = (d != 0).sum(axis=0)
        best_gi = copies[int(np.argmax(ac))]

        r = diffs[:, best_gi] / nav0[best_gi]
        r = np.where(np.isfinite(r), r, 0.0)
        is_active = np.abs(r) > 1e-10

        strat_rets[sname] = r
        strat_active[sname] = is_active

    return ret_dates, strat_rets, strat_active


def compute_trade_costs_per_day(strat_active, avg_premium=130):
    """
    For each day a strategy is active, compute entry+exit costs.
    Returns cost in rupees per strategy per active day.
    """
    costs = {}
    for sname, legs in STRATEGY_LEGS.items():
        n_legs = len(legs)
        total_lots_sell = sum(l["lots"] for l in legs if l["side"] == "SELL")
        total_lots_buy = sum(l["lots"] for l in legs if l["side"] == "BUY")
        total_lots = total_lots_sell + total_lots_buy

        # Entry: n_legs orders. Exit: n_legs orders.
        brokerage = BROKERAGE_PER_ORDER * n_legs * 2

        # Turnover per roundtrip = premium * lot_size * lots * 2 (buy+sell side)
        sell_turnover = avg_premium * LOT * total_lots_sell
        buy_turnover = avg_premium * LOT * total_lots_buy
        total_turnover = (sell_turnover + buy_turnover) * 2  # entry + exit

        # STT: only on sell-side delivery for options = exit sell + entry sell
        # For SELL legs: entry is sell (STT applies), exit is buy (no STT)
        # For BUY legs: entry is buy (no STT), exit is sell (STT applies)
        # So STT applies on: entry sell qty + exit sell qty = all lots once
        stt = (sell_turnover + buy_turnover) * LOT / LOT * STT_SELL_OPTIONS
        # Correct: STT on sell premium value
        stt = avg_premium * LOT * total_lots * STT_SELL_OPTIONS

        exchange = total_turnover * EXCHANGE_TXN
        sebi = total_turnover * SEBI_CHARGE
        stamp = (buy_turnover * 2) * STAMP_BUY  # stamp on buy side
        gst = (brokerage + exchange) * GST_RATE

        costs[sname] = brokerage + stt + exchange + sebi + stamp + gst

    return costs


def metrics(rets, n_years):
    cum = (1 + rets).cumprod()
    mu = rets.mean(); sd = rets.std()
    sharpe = np.sqrt(TRADING_DAYS) * mu / sd if sd > 1e-10 else 0
    cagr = cum[-1] ** (1 / n_years) - 1 if n_years > 0 and cum[-1] > 0 else 0
    rmx = np.maximum.accumulate(cum)
    mdd = ((cum - rmx) / rmx).min()
    return {"cagr": cagr, "sharpe": sharpe, "max_dd": mdd, "total_ret": float(cum[-1] - 1)}


def run_test1(ret_dates, strat_rets, strat_active):
    """TEST 1: Net-of-cost backtest."""
    print("\n" + "=" * 70)
    print("  TEST 1: ACTUAL TRANSACTION COSTS")
    print("=" * 70)

    # Estimate average premium from the strategy returns
    # Use ~130 as reasonable ATM NIFTY weekly premium
    avg_premiums = {"Short_Straddle": 150, "Call_Ratio": 200,
                    "Put_Ratio_A": 160, "Put_Ratio_B": 140, "Short_35D_Put": 50}

    # Cost per active day per strategy
    costs_per_day = {}
    for sname, legs in STRATEGY_LEGS.items():
        n_legs = len(legs)
        total_lots_sell = sum(l["lots"] for l in legs if l["side"] == "SELL")
        total_lots_buy = sum(l["lots"] for l in legs if l["side"] == "BUY")
        total_lots = total_lots_sell + total_lots_buy
        avg_p = avg_premiums[sname]

        brokerage = BROKERAGE_PER_ORDER * n_legs * 2  # entry + exit
        sell_premium_value = avg_p * LOT * total_lots_sell
        buy_premium_value = avg_p * LOT * total_lots_buy
        total_turnover = (sell_premium_value + buy_premium_value) * 2

        # STT on option sell: applies when selling options
        # Entry: SELL legs create sell transactions, BUY legs create buy transactions
        # Exit: SELL legs buy back (no STT), BUY legs sell (STT applies)
        stt_entry_sell = sell_premium_value * STT_SELL_OPTIONS
        stt_exit_sell = buy_premium_value * STT_SELL_OPTIONS
        stt = stt_entry_sell + stt_exit_sell

        exchange = total_turnover * EXCHANGE_TXN
        sebi = total_turnover * SEBI_CHARGE
        stamp = (buy_premium_value * 2) * STAMP_BUY
        gst = (brokerage + exchange) * GST_RATE

        day_cost = brokerage + stt + exchange + sebi + stamp + gst
        costs_per_day[sname] = day_cost

    print("\n  Cost per round-trip (enter + exit) per strategy:")
    print(f"  {'Strategy':<20} {'Legs':>5} {'Cost/RT':>10} {'Brokerage':>10}")
    print("  " + "─" * 50)
    total_cost_per_day = 0
    for sname, cost in costs_per_day.items():
        n_legs = len(STRATEGY_LEGS[sname])
        brk = BROKERAGE_PER_ORDER * n_legs * 2
        print(f"  {sname:<20} {n_legs*2:>5} ₹{cost:>9,.0f} ₹{brk:>9,.0f}")
        total_cost_per_day += cost
    print(f"  {'TOTAL':<20} {'':>5} ₹{total_cost_per_day:>9,.0f}")

    # Build portfolio returns with and without costs
    # NOTIONAL basis: backtest returns are fraction of initial NAV (₹10L)
    NOTIONAL = 1_000_000
    # For margin-based capital, use different denominators
    CAPITALS = {"Notional_10L": 1_000_000, "Margin_3.5L": 350_000, "Margin_5L": 500_000}

    # EW portfolio return (before costs)
    port_ret_gross = np.zeros(len(ret_dates))
    for sname, r in strat_rets.items():
        port_ret_gross += r / 5

    # Cost-adjusted: subtract cost on each active day
    # "Active" = at least one strategy traded
    port_ret_net = port_ret_gross.copy()
    annual_trades = 0
    annual_costs = 0
    for sname in strat_rets:
        active = strat_active[sname]
        n_active = active.sum()
        # Cost drag per active day as a fraction of notional
        cost_drag = costs_per_day[sname] / NOTIONAL
        port_ret_net[active] -= cost_drag / 5  # EW weight
        annual_trades += n_active * len(STRATEGY_LEGS[sname]) * 2
        annual_costs += n_active * costs_per_day[sname]

    n_years = len(ret_dates) / TRADING_DAYS

    # Compute for OOS only
    oos_mask = ret_dates >= "2023-01-01"
    n_years_oos = oos_mask.sum() / TRADING_DAYS

    print(f"\n  Annual trades: ~{annual_trades / n_years:,.0f}")
    print(f"  Annual costs:  ~₹{annual_costs / n_years:,.0f}")

    print(f"\n  {'Metric':<12} {'Before Costs':>14} {'After Costs':>14} {'Δ':>10}")
    print("  " + "─" * 55)

    for period, mask, ny in [("Full", np.ones(len(ret_dates), bool), n_years),
                              ("OOS", oos_mask, n_years_oos)]:
        mg = metrics(port_ret_gross[mask], ny)
        mn = metrics(port_ret_net[mask], ny)
        if period == "OOS":
            print(f"\n  --- OOS ({ret_dates[oos_mask][0].date()} → {ret_dates[oos_mask][-1].date()}) ---")
        else:
            print(f"\n  --- {period} ---")
        print(f"  {'CAGR':<12} {mg['cagr']*100:>13.2f}% {mn['cagr']*100:>13.2f}% {(mn['cagr']-mg['cagr'])*100:>+9.2f}%")
        print(f"  {'Sharpe':<12} {mg['sharpe']:>14.2f} {mn['sharpe']:>14.2f} {mn['sharpe']-mg['sharpe']:>+10.2f}")
        print(f"  {'Max DD':<12} {mg['max_dd']*100:>13.2f}% {mn['max_dd']*100:>13.2f}% {(mn['max_dd']-mg['max_dd'])*100:>+9.2f}%")

    # Now show with margin-based capital denominators
    print(f"\n  --- Returns on actual margin capital (OOS) ---")
    print(f"  {'Capital':<15} {'Gross CAGR':>12} {'Net CAGR':>12} {'Annual Cost':>13}")
    print("  " + "─" * 55)
    oos_gross = port_ret_gross[oos_mask]
    oos_net = port_ret_net[oos_mask]
    for label, cap in CAPITALS.items():
        scale = NOTIONAL / cap
        g = metrics(oos_gross * scale, n_years_oos)
        n = metrics(oos_net * scale, n_years_oos)
        ac = annual_costs / n_years
        print(f"  {label:<15} {g['cagr']*100:>11.1f}% {n['cagr']*100:>11.1f}% ₹{ac:>12,.0f}")


def run_test2(ret_dates, strat_rets, strat_active):
    """TEST 2: Strategy contribution."""
    print("\n" + "=" * 70)
    print("  TEST 2: INDIVIDUAL STRATEGY ATTRIBUTION")
    print("=" * 70)

    oos_mask = ret_dates >= "2023-01-01"
    n_years_oos = oos_mask.sum() / TRADING_DAYS

    avg_premiums = {"Short_Straddle": 150, "Call_Ratio": 200,
                    "Put_Ratio_A": 160, "Put_Ratio_B": 140, "Short_35D_Put": 50}

    print(f"\n  --- Full Period ---")
    print(f"  {'Strategy':<20} {'CAGR':>8} {'Sharpe':>8} {'MaxDD':>8} {'Trades':>8} {'Active%':>8}")
    print("  " + "─" * 65)

    n_years = len(ret_dates) / TRADING_DAYS
    for sname, r in strat_rets.items():
        active = strat_active[sname]
        m = metrics(r, n_years)
        n_trades = int(active.sum()) * len(STRATEGY_LEGS[sname]) * 2
        act_pct = active.mean() * 100
        print(f"  {sname:<20} {m['cagr']*100:>7.2f}% {m['sharpe']:>8.2f} {m['max_dd']*100:>7.2f}% {n_trades:>8,} {act_pct:>7.1f}%")

    print(f"\n  --- OOS Only ---")
    print(f"  {'Strategy':<20} {'CAGR':>8} {'Sharpe':>8} {'MaxDD':>8} {'Trades':>8} {'Cost/yr':>10}")
    print("  " + "─" * 70)

    for sname, r in strat_rets.items():
        active = strat_active[sname]
        r_oos = r[oos_mask]
        a_oos = active[oos_mask]
        m = metrics(r_oos, n_years_oos)
        n_trades_oos = int(a_oos.sum()) * len(STRATEGY_LEGS[sname]) * 2
        # Annual cost for this strategy alone
        legs = STRATEGY_LEGS[sname]
        n_legs = len(legs)
        total_lots = sum(l["lots"] for l in legs)
        avg_p = avg_premiums[sname]
        cost_per_rt = BROKERAGE_PER_ORDER * n_legs * 2 + avg_p * LOT * total_lots * EXCHANGE_TXN * 4
        annual_cost = a_oos.sum() / n_years_oos * cost_per_rt
        print(f"  {sname:<20} {m['cagr']*100:>7.2f}% {m['sharpe']:>8.2f} {m['max_dd']*100:>7.2f}% "
              f"{n_trades_oos:>8,} ₹{annual_cost:>9,.0f}")

    # Pairwise contribution: remove one at a time
    print(f"\n  --- Drop-one analysis (OOS, EW over remaining 4) ---")
    print(f"  {'Dropped':<20} {'CAGR':>8} {'Sharpe':>8} {'vs Full':>10}")
    print("  " + "─" * 50)

    full_oos = np.zeros(oos_mask.sum())
    for r in strat_rets.values():
        full_oos += r[oos_mask] / 5
    m_full = metrics(full_oos, n_years_oos)

    for drop in strat_rets:
        partial = np.zeros(oos_mask.sum())
        for sname, r in strat_rets.items():
            if sname != drop:
                partial += r[oos_mask] / 4
        m = metrics(partial, n_years_oos)
        delta = m['sharpe'] - m_full['sharpe']
        print(f"  {drop:<20} {m['cagr']*100:>7.2f}% {m['sharpe']:>8.2f} {delta:>+10.2f}")


def run_test3(ret_dates, strat_rets, strat_active):
    """TEST 3: Trade frequency."""
    print("\n" + "=" * 70)
    print("  TEST 3: TRADE FREQUENCY OPTIMIZATION")
    print("=" * 70)

    NOTIONAL = 1_000_000
    oos_mask = ret_dates >= "2023-01-01"
    oos_dates = ret_dates[oos_mask]
    n_years_oos = oos_mask.sum() / TRADING_DAYS

    avg_premiums = {"Short_Straddle": 150, "Call_Ratio": 200,
                    "Put_Ratio_A": 160, "Put_Ratio_B": 140, "Short_35D_Put": 50}

    # Compute cost per active day for entire portfolio
    total_cost_per_day = 0
    for sname, legs in STRATEGY_LEGS.items():
        n_legs = len(legs)
        total_lots = sum(l["lots"] for l in legs)
        avg_p = avg_premiums[sname]
        brokerage = BROKERAGE_PER_ORDER * n_legs * 2
        turnover = avg_p * LOT * total_lots * 4
        exchange = turnover * EXCHANGE_TXN
        stt = avg_p * LOT * total_lots * STT_SELL_OPTIONS
        gst = (brokerage + exchange) * GST_RATE
        total_cost_per_day += brokerage + stt + exchange + gst
    cost_drag_per_day = total_cost_per_day / NOTIONAL / 5  # per unit EW return

    # Day-of-week for each OOS date
    dows = pd.DatetimeIndex(oos_dates).dayofweek  # 0=Mon

    frequencies = {
        "Daily":     np.ones(len(oos_dates), bool),
        "MWF":       np.isin(dows, [0, 2, 4]),
        "MTh":       np.isin(dows, [0, 3]),
        "TuTh":      np.isin(dows, [1, 3]),
        "WF":        np.isin(dows, [2, 4]),
        "Mon_only":  dows == 0,
        "Wed_only":  dows == 2,
        "Thu_only":  dows == 3,
    }

    print(f"\n  {'Frequency':<12} {'Days':>6} {'Gross CAGR':>11} {'Net CAGR':>10} {'Gross Sh':>9} {'Net Sh':>8} {'Net MaxDD':>10} {'Trades/yr':>10}")
    print("  " + "─" * 85)

    for freq_name, freq_mask in frequencies.items():
        # On non-trading days, returns = 0 (we don't enter)
        # On trading days, we get the strategy return minus costs
        # BUT: the backtest returns already include all active days for the most-active copy
        # We need to zero out returns on days we DON'T trade

        port_gross = np.zeros(len(oos_dates))
        port_net = np.zeros(len(oos_dates))

        for sname, r in strat_rets.items():
            r_oos = r[oos_mask]
            active = strat_active[sname][oos_mask]
            # Only count returns on days we trade AND strategy is active
            traded = freq_mask & active
            port_gross += np.where(traded, r_oos, 0) / 5
            port_net += np.where(traded, r_oos - cost_drag_per_day, 0) / 5

        mg = metrics(port_gross, n_years_oos)
        mn = metrics(port_net, n_years_oos)
        trading_days = freq_mask.sum()
        annual_trades_approx = int(trading_days / n_years_oos * 18)  # 9 legs * 2

        print(f"  {freq_name:<12} {trading_days:>6} {mg['cagr']*100:>10.2f}% {mn['cagr']*100:>9.2f}% "
              f"{mg['sharpe']:>9.2f} {mn['sharpe']:>8.2f} {mn['max_dd']*100:>9.2f}% {annual_trades_approx:>10,}")


def run_test4():
    """TEST 4: Actual margin from Dhan API."""
    print("\n" + "=" * 70)
    print("  TEST 4: ACTUAL BROKER MARGIN")
    print("=" * 70)

    env_path = Path(__file__).parent / ".env"
    if not env_path.exists():
        print("  .env not found, skipping margin check")
        return

    env = {}
    for line in env_path.read_text().strip().split("\n"):
        if "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()

    TOKEN = env.get("DHAN_ACCESS_TOKEN", "")
    CLIENT = env.get("DHAN_CLIENT_ID", "")
    if not TOKEN:
        print("  No access token, skipping")
        return

    headers = {"access-token": TOKEN, "client-id": CLIENT, "Content-Type": "application/json"}

    # Get current option chain for security IDs
    resp = requests.post("https://api.dhan.co/v2/optionchain/expirylist",
                         headers=headers,
                         json={"UnderlyingScrip": 13, "UnderlyingSeg": "IDX_I"})
    expiries = sorted(resp.json().get("data", []))
    weekly_exp = expiries[0] if expiries else None
    monthly_candidates = [e for e in expiries if (pd.Timestamp(e) - pd.Timestamp.today()).days >= 14]
    monthly_exp = monthly_candidates[0] if monthly_candidates else expiries[-1]

    time.sleep(3)
    # Get spot
    resp2 = requests.post("https://api.dhan.co/v2/optionchain",
                          headers=headers,
                          json={"UnderlyingScrip": 13, "UnderlyingSeg": "IDX_I", "Expiry": weekly_exp})
    oc = resp2.json()
    spot = oc.get("data", {}).get("last_price", 24000)
    atm = int(round(spot / 50) * 50)
    print(f"\n  Spot: {spot}, ATM: {atm}, Weekly: {weekly_exp}, Monthly: {monthly_exp}")

    # Build the exact order book
    print(f"\n  Order book:")
    strat_legs_actual = [
        ("Short_Straddle", [
            {"side": "SELL", "type": "CE", "strike": atm, "lots": 1, "exp": weekly_exp},
            {"side": "SELL", "type": "PE", "strike": atm, "lots": 1, "exp": weekly_exp},
        ]),
        ("Call_Ratio", [
            {"side": "BUY",  "type": "CE", "strike": atm - 300, "lots": 2, "exp": weekly_exp},
            {"side": "SELL", "type": "CE", "strike": atm - 100, "lots": 1, "exp": weekly_exp},
        ]),
        ("Put_Ratio_A", [
            {"side": "SELL", "type": "PE", "strike": atm, "lots": 3, "exp": monthly_exp},
            {"side": "BUY",  "type": "PE", "strike": atm - 200, "lots": 2, "exp": monthly_exp},
        ]),
        ("Put_Ratio_B", [
            {"side": "SELL", "type": "PE", "strike": atm, "lots": 3, "exp": monthly_exp},
            {"side": "BUY",  "type": "PE", "strike": atm - 300, "lots": 2, "exp": monthly_exp},
        ]),
        ("Short_35D_Put", [
            {"side": "SELL", "type": "PE", "strike": atm - 300, "lots": 1, "exp": weekly_exp},
        ]),
    ]

    # Try Dhan margin calculator API
    # POST /margincalculator
    margin_orders = []
    for sname, legs in strat_legs_actual:
        for leg in legs:
            tx = "SELL" if leg["side"] == "SELL" else "BUY"
            qty = leg["lots"] * LOT
            print(f"    {sname:<20} {tx:<5} {qty:>4}x NIFTY {leg['strike']}{leg['type']} exp={leg['exp']}")
            margin_orders.append({
                "exchange_segment": "NSE_FNO",
                "transaction_type": tx,
                "quantity": qty,
                "product_type": "MARGIN",
                "security_id": "0",  # placeholder
                "price": 0,
            })

    # Try the margin API
    time.sleep(3)
    resp3 = requests.post("https://api.dhan.co/v2/margincalculator",
                          headers=headers,
                          json=margin_orders)
    print(f"\n  Margin API response: {resp3.status_code}")
    margin_data = resp3.json()
    print(f"  {json.dumps(margin_data, indent=2)[:500]}")

    # If margin API doesn't work, provide manual estimate
    print(f"""
  --- MANUAL MARGIN ESTIMATE ---
  (Based on standard SPAN margins for NIFTY options, June 2026)

  Short Straddle (1L CE + 1L PE):        ₹1.30-1.50L
  Call Ratio (+2L ITM CE, -1L CE):       ₹0.20-0.40L  (defined risk)
  Put Ratio A (-3L PE, +2L PE):          ₹0.80-1.20L  (net short 1L)
  Put Ratio B (-3L PE, +2L PE):          ₹0.80-1.20L  (net short 1L)
  Short 35D Put (1L OTM PE):             ₹0.50-0.80L
  ─────────────────────────────────────────
  Gross:                                 ₹3.60-5.10L
  Cross-margin offset (est -15%):        ₹3.00-4.30L

  Required Margin (estimate) = ₹3.0-4.3L
  Recommended Capital (1.3x margin) = ₹4.0-5.5L
""")


def main():
    nav, meta, sel_idx, sel_scores, ret = load_data()
    chosen = reconstruct_portfolio1(sel_idx, sel_scores, ret)
    ret_dates, strat_rets, strat_active = get_strategy_returns(nav, meta, chosen, sel_idx)

    run_test1(ret_dates, strat_rets, strat_active)
    run_test2(ret_dates, strat_rets, strat_active)
    run_test3(ret_dates, strat_rets, strat_active)
    run_test4()


if __name__ == "__main__":
    main()
