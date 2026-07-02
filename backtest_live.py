"""
Backtest the live_trader's "enter every day" strategy against csv2.csv.

Validates that the 5 Portfolio_1 structures generate positive returns
when traded daily (not cherry-picked entry timing).

Usage:
    python backtest_live.py
"""

import numpy as np, pickle, pandas as pd, os, sys

CACHE_DIR = os.path.join(os.path.dirname(__file__), "..", "cache_v7")
RESULTS_DIR = os.path.join(os.path.dirname(__file__), "results_v7")
os.makedirs(RESULTS_DIR, exist_ok=True)

TRADING_DAYS = 252
INSAMPLE_END = "2022-12-31"

def load():
    nav = np.load(os.path.join(CACHE_DIR, "nav.npy"))
    with open(os.path.join(CACHE_DIR, "meta.pkl"), "rb") as f:
        meta = pickle.load(f)
    sel_idx = np.load(os.path.join(CACHE_DIR, "sel_idx.npy"))
    sel_scores = np.load(os.path.join(CACHE_DIR, "sel_scores.npy"))
    ret = np.load(os.path.join(CACHE_DIR, "ret.npy"))
    return nav, meta, sel_idx, sel_scores, ret


def reconstruct_portfolio1(sel_idx, sel_scores, ret):
    R = ret[:, sel_idx].astype(np.float64)
    corr = np.corrcoef(R.T)
    np.fill_diagonal(corr, 0.0)
    chosen = []
    available = list(range(len(sel_idx)))
    while len(chosen) < 5 and available:
        best_cand = None; best_score = np.inf
        for cand in available:
            score = -float(sel_scores[cand]) if not chosen else float(np.mean([corr[cand, j] for j in chosen]))
            if score < best_score:
                best_score = score; best_cand = cand
        chosen.append(best_cand)
        available.remove(best_cand)
    return chosen


def find_most_active_copy(nav, names, target_name):
    copies = [j for j, n in enumerate(names) if n == target_name]
    if not copies:
        return None
    diffs = np.diff(nav[:, copies].astype(np.float64), axis=0)
    active_counts = (diffs != 0).sum(axis=0)
    return copies[int(np.argmax(active_counts))]


def compute_metrics(rets, n_years):
    cum = (1 + rets).cumprod()
    mu = rets.mean(); sd = rets.std()
    sharpe = np.sqrt(TRADING_DAYS) * mu / sd if sd > 1e-10 else 0
    cagr = cum[-1] ** (1 / n_years) - 1
    rmx = np.maximum.accumulate(cum)
    mdd = ((cum - rmx) / rmx).min()
    calmar = cagr / abs(mdd) if mdd < -1e-6 else 0
    dn = rets[rets < 0]
    sortino = np.sqrt(TRADING_DAYS) * mu / dn.std() if len(dn) > 1 and dn.std() > 1e-10 else 0
    hit = (rets > 0).mean()
    active = (np.abs(rets) > 1e-10).mean()
    return {
        "sharpe": sharpe, "cagr": cagr, "max_dd": mdd, "calmar": calmar,
        "sortino": sortino, "total_ret": float(cum[-1] - 1),
        "hit_rate": hit, "active_pct": active * 100, "cum": cum,
    }


def main():
    nav, meta, sel_idx, sel_scores, ret = load()
    names = meta["names"]
    dates = meta["dates"]
    ret_dates = dates[1:]
    diffs_all = np.diff(nav.astype(np.float64), axis=0)
    nav0 = nav[0].astype(np.float64)

    chosen = reconstruct_portfolio1(sel_idx, sel_scores, ret)

    print("=" * 80)
    print("BACKTEST: live_trader Portfolio_1 — 'enter every day' version")
    print("=" * 80)

    # Get most-active copy for each strategy
    strat_gis = []
    for li in chosen:
        gi = int(sel_idx[li])
        name = names[gi]
        gi_max = find_most_active_copy(nav, names, name)
        n_active_sel = int((diffs_all[:, gi] != 0).sum())
        n_active_max = int((diffs_all[:, gi_max] != 0).sum())
        strat_gis.append(gi_max)
        print(f"\n  {name[:70]}")
        print(f"    v7-selected: gi={gi}, {n_active_sel} active days")
        print(f"    live-proxy:  gi={gi_max}, {n_active_max} active days (most active copy)")

    # Build EW portfolio returns
    port_ret = np.zeros(len(ret_dates))
    strat_rets = {}
    for i, gi in enumerate(strat_gis):
        r = diffs_all[:, gi] / nav0[gi]
        r = np.where(np.isfinite(r), r, 0.0)
        strat_rets[i] = r
        port_ret += r / len(strat_gis)

    # Also build the v7-selected version for comparison
    port_ret_sel = np.zeros(len(ret_dates))
    for li in chosen:
        gi = int(sel_idx[li])
        r = diffs_all[:, gi] / nav0[gi]
        r = np.where(np.isfinite(r), r, 0.0)
        port_ret_sel += r / len(chosen)

    is_mask = ret_dates <= INSAMPLE_END
    oos_mask = ret_dates >= "2023-01-01"

    print("\n" + "=" * 80)
    print("PORTFOLIO METRICS")
    print("=" * 80)
    header = f"  {'Period':<8} {'Sharpe':>8} {'CAGR%':>8} {'MaxDD%':>8} {'Calmar':>8} {'Sortino':>8} {'TotRet%':>9} {'Active%':>8}"

    for label, rets in [("LIVE PROXY (enter every day)", port_ret), ("V7 SELECTED (cherry-picked)", port_ret_sel)]:
        print(f"\n  {label}")
        print(header)
        print("  " + "─" * 75)
        for pname, mask in [("Full", np.ones(len(rets), bool)), ("IS", is_mask), ("OOS", oos_mask)]:
            r = rets[mask]
            ny = len(r) / TRADING_DAYS
            m = compute_metrics(r, ny)
            print(f"  {pname:<8} {m['sharpe']:>8.2f} {m['cagr']*100:>7.2f}% {m['max_dd']*100:>7.2f}% "
                  f"{m['calmar']:>8.2f} {m['sortino']:>8.2f} {m['total_ret']*100:>8.2f}% {m['active_pct']:>7.1f}%")

    # Annual breakdown
    print(f"\n{'─'*80}")
    print(f"  {'Year':>6}  {'Live Sharpe':>12}  {'Live CAGR%':>11}  {'Sel Sharpe':>11}  {'Sel CAGR%':>10}")
    print(f"  {'─'*52}")
    for yr in range(2019, 2026):
        mask = ret_dates.year == yr
        if mask.sum() == 0:
            continue
        rl = port_ret[mask]; rs = port_ret_sel[mask]
        sh_l = np.sqrt(252) * rl.mean() / rl.std() if rl.std() > 1e-10 else 0
        sh_s = np.sqrt(252) * rs.mean() / rs.std() if rs.std() > 1e-10 else 0
        cagr_l = float((1 + rl).prod() - 1) * 100
        cagr_s = float((1 + rs).prod() - 1) * 100
        is_oos = "IS" if yr <= 2022 else "OOS"
        print(f"  {yr:>6}  {sh_l:>12.2f}  {cagr_l:>10.2f}%  {sh_s:>11.2f}  {cagr_s:>9.2f}%  {is_oos}")

    # Per-strategy metrics
    print(f"\n{'─'*80}")
    print("PER-STRATEGY METRICS (live proxy, full period)")
    print(f"  {'#':>2} {'Sharpe':>8} {'CAGR%':>8} {'MaxDD%':>8} {'Active%':>8}")
    for i, gi in enumerate(strat_gis):
        r = strat_rets[i]
        ny = len(r) / TRADING_DAYS
        m = compute_metrics(r, ny)
        print(f"  {i+1:>2} {m['sharpe']:>8.2f} {m['cagr']*100:>7.2f}% {m['max_dd']*100:>7.2f}% {m['active_pct']:>7.1f}%")

    # Rolling 150-day Sharpe
    window = 150
    rolling_sh = []
    for end in range(window - 1, len(port_ret)):
        start = end - window + 1
        r = port_ret[start:end + 1]
        mu = r.mean(); sd = r.std()
        sh = np.sqrt(TRADING_DAYS) * mu / sd if sd > 1e-10 else 0
        rolling_sh.append({"date": str(ret_dates[end].date()), "sharpe": round(sh, 3),
                           "period": "IS" if str(ret_dates[end].date()) <= INSAMPLE_END else "OOS"})

    rdf = pd.DataFrame(rolling_sh)
    is_roll = rdf[rdf["period"] == "IS"]["sharpe"]
    oos_roll = rdf[rdf["period"] == "OOS"]["sharpe"]
    print(f"\n{'─'*80}")
    print(f"ROLLING {window}-DAY SHARPE (live proxy, EW)")
    print(f"  IS:  median={is_roll.median():.2f}  min={is_roll.min():.2f}  pct_positive={int((is_roll>0).mean()*100)}%")
    print(f"  OOS: median={oos_roll.median():.2f}  min={oos_roll.min():.2f}  pct_positive={int((oos_roll>0).mean()*100)}%")

    # Save outputs
    eq_df = pd.DataFrame({
        "date": ret_dates.strftime("%Y-%m-%d"),
        "live_proxy_cum": (1 + port_ret).cumprod(),
        "v7_selected_cum": (1 + port_ret_sel).cumprod(),
    })
    eq_df.to_csv(os.path.join(RESULTS_DIR, "live_backtest.csv"), index=False)
    rdf.to_csv(os.path.join(RESULTS_DIR, "live_rolling_sharpe.csv"), index=False)
    print(f"\nSaved: {RESULTS_DIR}/live_backtest.csv, live_rolling_sharpe.csv")


if __name__ == "__main__":
    main()
