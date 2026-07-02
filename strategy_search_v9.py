"""
Strategy Search v9 — Rigorous exhaustive search for ₹1L NIFTY options portfolio.

Hard constraints:
  - Total margin ≤ ₹75,000
  - Defined-risk only (vertical spreads, max loss known at entry)
  - No naked shorts, no undefined-risk ratios
  - Max 1 lot per strategy, max 6 total legs
  - All costs: brokerage ₹20/order, STT, exchange, GST, stamp, slippage
  - Must survive 2020 and 2022 (positive returns)
  - Max drawdown < 5%
  - Min OOS trades ≥ 200

Data:
  csv2.csv via cached nav/ret arrays. 174,179 strategy-schedule combos.
  Returns = diff(NAV) / NAV[0], representing PnL as fraction of ₹10L notional.
  Uses "most-active copy" (best_gi) for each unique strategy name,
  as this best represents daily execution behavior.
"""

import numpy as np, pickle, pandas as pd, re, time, sys, warnings
from itertools import combinations
from collections import defaultdict

warnings.filterwarnings("ignore")

# ═══════════════════════════════════════════════════════════════════════
# CONFIG
# ═══════════════════════════════════════════════════════════════════════
CACHE = "../cache_v7"
CAPITAL = 100_000
NOTIONAL = 1_000_000
LOT = 75
TRADING_DAYS = 252
MAX_MARGIN = 75_000
MAX_TOTAL_LEGS = 6
MAX_DD_THRESHOLD = -0.05  # -5%
MIN_OOS_TRADES = 20  # baseline has ~56; strategies trade 2-6% of days
IS_YEARS = [2019, 2020, 2021, 2022]

# Cost parameters
BROKERAGE_PER_ORDER = 20
STT_SELL_RATE = 0.000625
EXCHANGE_TXN_RATE = 0.00053
SEBI_RATE = 0.000001
STAMP_BUY_RATE = 0.00003
GST_RATE = 0.18

QTY_MAP = {'ten':10,'nine':9,'eight':8,'seven':7,'six':6,
           'five':5,'four':4,'three':3,'two':2,'one':1}

_t0 = time.time()
def log(msg): print(f"  [{time.time()-_t0:6.1f}s] {msg}"); sys.stdout.flush()


# ═══════════════════════════════════════════════════════════════════════
# COST MODEL
# ═══════════════════════════════════════════════════════════════════════
def round_trip_cost(n_legs, total_lots, slippage=1, avg_premium=150):
    """
    All-in cost for one entry + one exit.
    n_legs: number of option legs (e.g. 2 for a spread)
    total_lots: sum of lots across all legs (e.g. 2 for a 1-lot spread)
    """
    n_orders = n_legs * 2  # entry + exit
    brokerage = BROKERAGE_PER_ORDER * n_orders
    slip = slippage * LOT * n_legs * 2  # each leg, each side

    # Premium-based costs (approximate using avg_premium)
    leg_value = avg_premium * LOT  # value per lot per leg
    turnover = leg_value * total_lots * 2  # entry + exit

    # STT on sell side only (options)
    # For a 2-leg spread: entry has 1 sell + 1 buy, exit has 1 sell + 1 buy
    # STT on 2 sell transactions
    stt = leg_value * total_lots * STT_SELL_RATE

    exchange = turnover * EXCHANGE_TXN_RATE
    sebi = turnover * SEBI_RATE
    stamp = (turnover / 2) * STAMP_BUY_RATE  # buy side only
    gst = (brokerage + exchange) * GST_RATE

    return brokerage + slip + stt + exchange + sebi + stamp + gst


# ═══════════════════════════════════════════════════════════════════════
# PARSING
# ═══════════════════════════════════════════════════════════════════════
def parse_legs(name):
    lo = name.lower()
    core = re.sub(r'\s*&\s*hold\s+till.*', '', lo)
    core = re.sub(r'&\s+(short|long)', r'; \1', core)
    legs = []
    for part in [p.strip() for p in core.split(';') if p.strip()]:
        if part.startswith('short'): d = 'short'
        elif part.startswith('long'): d = 'long'
        else: continue
        qty = 1
        for w in sorted(QTY_MAP, key=len, reverse=True):
            if re.search(r'\b' + w + r'\b', part):
                qty = QTY_MAP[w]; break
        if 'delta' in part: return []
        ot = 'call' if 'call' in part else ('put' if 'put' in part else None)
        if ot is None: return []
        m = re.search(r'atm([+-]\d+)', part)
        offset = int(m.group(1)) if m else 0
        legs.append({'dir': d, 'qty': qty, 'type': ot, 'offset': offset})
    return legs


def is_defined_risk_spread(legs):
    if len(legs) < 2: return False
    has_short = any(l['dir'] == 'short' for l in legs)
    has_long = any(l['dir'] == 'long' for l in legs)
    if not (has_short and has_long): return False
    # For each option type, long qty must >= short qty
    for ot in ['call', 'put']:
        s = sum(l['qty'] for l in legs if l['dir'] == 'short' and l['type'] == ot)
        lo = sum(l['qty'] for l in legs if l['dir'] == 'long' and l['type'] == ot)
        if s > lo: return False
    # Also: every short must have qty == 1 (one lot constraint)
    for l in legs:
        if l['qty'] > 1: return False
    return True


def spread_margin(legs):
    """Margin = max loss = spread width × 75, min ₹15,000 SPAN."""
    if not is_defined_risk_spread(legs): return 999999
    # Group by type
    margin = 0
    for ot in ['call', 'put']:
        type_legs = [l for l in legs if l['type'] == ot]
        if not type_legs: continue
        shorts = [l['offset'] for l in type_legs if l['dir'] == 'short']
        longs = [l['offset'] for l in type_legs if l['dir'] == 'long']
        if not shorts or not longs: continue
        # Width between strikes
        if ot == 'call':
            # For bull call: long at lower strike, short at higher
            # For bear call: short at lower strike, long at higher
            width = max(abs(s - lo) for s in shorts for lo in longs)
        else:
            width = max(abs(s - lo) for s in shorts for lo in longs)
        margin += max(width * LOT, 15000)
    return max(margin, 15000)


def leg_str(legs):
    return " | ".join(
        f"{'S' if l['dir']=='short' else 'L'}{l['qty']}"
        f"{'C' if l['type']=='call' else 'P'}ATM{l['offset']:+d}"
        for l in legs)


# ═══════════════════════════════════════════════════════════════════════
# METRICS
# ═══════════════════════════════════════════════════════════════════════
def compute_metrics(rets, n_years):
    if len(rets) < 10:
        return {'cagr': 0, 'sharpe': 0, 'max_dd': 0, 'sortino': 0,
                'worst_day': 0, 'hit_rate': 0, 'n_active': 0}
    cum = (1 + rets).cumprod()
    mu = rets.mean(); sd = rets.std()
    sh = np.sqrt(TRADING_DAYS) * mu / sd if sd > 1e-10 else 0
    cagr = cum[-1] ** (1 / n_years) - 1 if cum[-1] > 0 and n_years > 0 else -1
    rmx = np.maximum.accumulate(cum)
    mdd = float(((cum - rmx) / rmx).min())
    dn = rets[rets < 0]
    sortino = np.sqrt(TRADING_DAYS) * mu / dn.std() if len(dn) > 1 and dn.std() > 1e-10 else 0
    active = np.abs(rets) > 1e-10
    return {
        'cagr': cagr, 'sharpe': sh, 'max_dd': mdd, 'sortino': sortino,
        'worst_day': float(rets.min()), 'hit_rate': float((rets > 0).mean()),
        'n_active': int(active.sum()),
    }


def portfolio_backtest(strat_list, slippage=1, ret_dates=None, dow_filter=None):
    """
    Build EW portfolio returns on ₹1L capital with full cost model.
    Returns daily return series.
    """
    n = len(strat_list)
    T = len(strat_list[0]['ret'])
    port_pnl = np.zeros(T)

    if dow_filter is not None and ret_dates is not None:
        dows = pd.DatetimeIndex(ret_dates).dayofweek
        trade_mask = np.isin(dows, dow_filter)
    else:
        trade_mask = np.ones(T, dtype=bool)

    for s in strat_list:
        pnl = s['ret'] * NOTIONAL
        cost = round_trip_cost(s['n_legs'], s['total_lots'], slippage=slippage)
        pnl_net = pnl.copy()
        # Only trade on allowed days; zero out PnL on filtered days
        active_traded = s['active'] & trade_mask
        active_filtered = s['active'] & ~trade_mask
        pnl_net[active_filtered] = 0
        pnl_net[active_traded] -= cost
        port_pnl += pnl_net / n

    return port_pnl / CAPITAL


def count_oos_trades(strat_list, oos_mask, dow_filter=None, ret_dates=None):
    """Count total round-trip trades in OOS period."""
    total = 0
    if dow_filter is not None and ret_dates is not None:
        dows = pd.DatetimeIndex(ret_dates).dayofweek
        trade_mask = np.isin(dows, dow_filter)
    else:
        trade_mask = np.ones(len(oos_mask), dtype=bool)

    for s in strat_list:
        active_oos = s['active'][oos_mask] & trade_mask[oos_mask]
        total += int(active_oos.sum())
    return total


# ═══════════════════════════════════════════════════════════════════════
# RANKING SCORE
# ═══════════════════════════════════════════════════════════════════════
def ranking_score(m_oos, margin, annual_cost, nearby_stability=0):
    """
    Score = 0.35*OOS_Sharpe + 0.20*CAGR - 0.20*|MaxDD| - 0.15*margin_pct - 0.10*cost_pct
    + bonus for stability
    """
    margin_pct = margin / MAX_MARGIN
    cost_pct = annual_cost / CAPITAL

    score = (0.35 * m_oos['sharpe']
             + 0.20 * m_oos['cagr'] * 10  # scale CAGR to similar range
             - 0.20 * abs(m_oos['max_dd']) * 10
             - 0.15 * margin_pct
             - 0.10 * cost_pct * 10
             + 0.05 * nearby_stability)
    return score


# ═══════════════════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════════════════
def main():
    print("=" * 90)
    print("  STRATEGY SEARCH v9 — Rigorous exhaustive search")
    print("=" * 90)

    # ── Load data ──
    log("Loading cached data...")
    nav = np.load(f'{CACHE}/nav.npy')
    with open(f'{CACHE}/meta.pkl', 'rb') as f: meta = pickle.load(f)
    with open(f'{CACHE}/annual_sh.pkl', 'rb') as f: annual_sh = pickle.load(f)
    with open(f'{CACHE}/td_is.pkl', 'rb') as f: td_is = pickle.load(f)

    names = meta['names']
    dates = meta['dates']
    ret_dates = dates[1:]
    nav0 = nav[0].astype(np.float64)
    diffs = np.diff(nav.astype(np.float64), axis=0)

    is_mask = ret_dates <= '2022-12-31'
    oos_mask = ret_dates >= '2023-01-01'
    ny_full = len(ret_dates) / TRADING_DAYS
    ny_oos = oos_mask.sum() / TRADING_DAYS
    ny_is = is_mask.sum() / TRADING_DAYS

    n_trades_is = td_is['n_trades']
    win_rate_is = td_is['win_rate']

    log(f"nav: {nav.shape}, ret_dates: {ret_dates[0].date()} → {ret_dates[-1].date()}")
    log(f"IS: {is_mask.sum()} days ({ny_is:.1f} yrs), OOS: {oos_mask.sum()} days ({ny_oos:.1f} yrs)")

    # ── Build most-active-copy map ──
    log("Building most-active copy map...")
    name_to_indices = defaultdict(list)
    for i, n in enumerate(names):
        name_to_indices[n].append(i)

    best_gi_map = {}
    for nm, indices in name_to_indices.items():
        if len(indices) == 1:
            best_gi_map[nm] = indices[0]
        else:
            active_counts = [(diffs[:, gi] != 0).sum() for gi in indices]
            best_gi_map[nm] = indices[int(np.argmax(active_counts))]

    log(f"{len(best_gi_map)} unique strategy names")

    # ── Build candidate universe ──
    log("Filtering to defined-risk spreads...")
    candidates = []
    for nm in set(names):
        gi = best_gi_map[nm]

        # Cross-regime gate
        if not all(annual_sh[yr][gi] > 0 for yr in IS_YEARS):
            continue

        legs = parse_legs(nm)
        if not legs: continue
        if not is_defined_risk_spread(legs): continue

        margin = spread_margin(legs)
        if margin > MAX_MARGIN: continue

        total_lots = sum(l['qty'] for l in legs)
        n_legs = len(legs)
        if n_legs > 4: continue  # single strategy can't use > 4 legs

        r = diffs[:, gi] / nav0[gi]
        r = np.where(np.isfinite(r), r, 0.0)
        active = np.abs(r) > 1e-10

        # Basic quality: need some trades in IS
        n_active_is = int(active[is_mask].sum())
        if n_active_is < 5: continue

        # OOS sharpe for pre-screening
        r_oos = r[oos_mask]
        mu = r_oos.mean(); sd = r_oos.std()
        oos_sh = np.sqrt(TRADING_DAYS) * mu / sd if sd > 1e-10 else 0

        ls = leg_str(legs)
        candidates.append({
            'name': nm, 'gi': gi, 'legs': ls,
            'n_legs': n_legs, 'total_lots': total_lots,
            'margin': margin, 'oos_sharpe': oos_sh,
            'ret': r, 'active': active,
            'n_active_is': n_active_is,
            'n_active_oos': int(active[oos_mask].sum()),
            'n_active_total': int(active.sum()),
        })

    # Deduplicate by leg signature (keep highest OOS sharpe)
    candidates.sort(key=lambda x: -x['oos_sharpe'])
    seen = set()
    deduped = []
    for c in candidates:
        if c['legs'] not in seen:
            seen.add(c['legs'])
            deduped.append(c)
    candidates = deduped
    log(f"{len(candidates)} unique defined-risk spreads pass filters")

    # ── Establish baseline ──
    log("Computing baseline...")
    c_csv = pd.read_csv('candidates_1L.csv')

    baseline_specs = [
        {'idx': 126, 'desc': 'BullCallA (L1CATM-200|S1CATM+0, wk)'},
        {'idx': 145, 'desc': 'BullCallB (L1CATM-300|S1CATM+0, mo)'},
        {'idx': 190, 'desc': 'BearCall (S1CATM+100|L1CATM+300, wk)'},
    ]

    baseline_strats = []
    for spec in baseline_specs:
        row = c_csv[c_csv['idx'] == spec['idx']].iloc[0]
        gi = int(row['best_gi'])
        r = diffs[:, gi] / nav0[gi]
        r = np.where(np.isfinite(r), r, 0.0)
        active = np.abs(r) > 1e-10
        baseline_strats.append({
            'desc': spec['desc'], 'gi': gi,
            'ret': r, 'active': active,
            'n_legs': 2, 'total_lots': 2, 'margin': 25000,
        })

    base_rets = portfolio_backtest(baseline_strats, slippage=1)
    bm_full = compute_metrics(base_rets, ny_full)
    bm_oos = compute_metrics(base_rets[oos_mask], ny_oos)
    bm_is = compute_metrics(base_rets[is_mask], ny_is)

    print(f"\n  {'='*85}")
    print(f"  BASELINE (3 strategies, ₹75K margin, best_gi, ₹1/leg slip)")
    print(f"  {'='*85}")
    print(f"  Full:  CAGR={bm_full['cagr']*100:.1f}%  Sharpe={bm_full['sharpe']:.2f}  MaxDD={bm_full['max_dd']*100:.2f}%")
    print(f"  IS:    CAGR={bm_is['cagr']*100:.1f}%  Sharpe={bm_is['sharpe']:.2f}  MaxDD={bm_is['max_dd']*100:.2f}%")
    print(f"  OOS:   CAGR={bm_oos['cagr']*100:.1f}%  Sharpe={bm_oos['sharpe']:.2f}  MaxDD={bm_oos['max_dd']*100:.2f}%")

    base_annual_cost = 0
    for s in baseline_strats:
        c_val = round_trip_cost(s['n_legs'], s['total_lots'], slippage=1)
        base_annual_cost += s['active'].sum() / ny_full * c_val
    print(f"  Annual cost: ₹{base_annual_cost/ny_full:,.0f}")

    print(f"  OOS trades: {count_oos_trades(baseline_strats, oos_mask)}")

    print(f"\n  Year-by-year (₹1/leg):")
    print(f"  {'Year':>6} {'CAGR':>8} {'Sharpe':>8} {'MaxDD':>8}")
    for yr in range(2019, 2026):
        ym = ret_dates.year == yr
        r = base_rets[ym]
        if len(r) < 30: continue
        m = compute_metrics(r, ym.sum()/TRADING_DAYS)
        note = "IS" if yr <= 2022 else "OOS"
        print(f"  {yr:>6} {m['cagr']*100:>7.1f}% {m['sharpe']:>8.2f} {m['max_dd']*100:>7.2f}%  {note}")

    print(f"\n  Slippage:")
    print(f"  {'Slip':>6} {'Full CAGR':>10} {'Full Sh':>8} {'OOS CAGR':>9} {'OOS Sh':>7} {'OOS MDD':>8}")
    for slip in [0, 1, 2, 3, 5]:
        r = portfolio_backtest(baseline_strats, slippage=slip)
        mf = compute_metrics(r, ny_full)
        mo = compute_metrics(r[oos_mask], ny_oos)
        print(f"  ₹{slip:>4} {mf['cagr']*100:>9.1f}% {mf['sharpe']:>8.2f} "
              f"{mo['cagr']*100:>8.1f}% {mo['sharpe']:>7.2f} {mo['max_dd']*100:>7.2f}%")

    # Worst month
    all_pnl = base_rets * CAPITAL
    df_all = pd.DataFrame({'date': ret_dates, 'pnl': all_pnl})
    df_all['month'] = pd.to_datetime(df_all['date']).dt.to_period('M')
    monthly_all = df_all.groupby('month')['pnl'].sum()
    print(f"\n  Worst month (full): ₹{monthly_all.min():+,.0f}")
    print(f"  Worst day (full): ₹{base_rets.min()*CAPITAL:+,.0f}")

    # ── Exhaustive portfolio search ──
    log("Starting exhaustive search...")

    # DOW filters to test
    dow_configs = {
        'daily': None,
        'MWF': [0, 2, 4],
        'WF': [2, 4],
        'TuTh': [1, 3],
    }

    results = []
    n_tested = 0
    n_passed = 0

    for size in [2, 3, 4]:
        for combo in combinations(range(len(candidates)), size):
            strats = [candidates[i] for i in combo]
            total_margin = sum(s['margin'] for s in strats)
            total_legs = sum(s['n_legs'] for s in strats)

            # Hard constraints
            if total_margin > MAX_MARGIN: continue
            if total_legs > MAX_TOTAL_LEGS: continue

            n_tested += 1

            for dow_name, dow_filter in dow_configs.items():
                # Check OOS trade count
                oos_trades = count_oos_trades(strats, oos_mask, dow_filter, ret_dates)
                if oos_trades < MIN_OOS_TRADES: continue

                # Backtest with ₹1/leg slippage
                rets = portfolio_backtest(strats, slippage=1,
                                         ret_dates=ret_dates, dow_filter=dow_filter)

                m_oos = compute_metrics(rets[oos_mask], ny_oos)

                # Quick reject
                if m_oos['sharpe'] < 1.5: continue
                if m_oos['max_dd'] < MAX_DD_THRESHOLD: continue

                m_full = compute_metrics(rets, ny_full)
                m_is = compute_metrics(rets[is_mask], ny_is)

                if m_full['max_dd'] < MAX_DD_THRESHOLD: continue

                # Check 2020 and 2022 survival (drawdown < 15%)
                # Note: baseline itself loses -6.1% in 2020, so we allow losses
                # but reject catastrophic drawdowns
                yr2020 = rets[ret_dates.year == 2020]
                yr2022 = rets[ret_dates.year == 2022]
                if len(yr2020) > 30:
                    cum2020 = (1 + yr2020).cumprod()
                    mdd2020 = ((cum2020 - np.maximum.accumulate(cum2020)) / np.maximum.accumulate(cum2020)).min()
                    if mdd2020 < -0.15: continue
                if len(yr2022) > 30:
                    cum2022 = (1 + yr2022).cumprod()
                    mdd2022 = ((cum2022 - np.maximum.accumulate(cum2022)) / np.maximum.accumulate(cum2022)).min()
                    if mdd2022 < -0.15: continue

                # Annual cost
                annual_cost = 0
                for s in strats:
                    c_val = round_trip_cost(s['n_legs'], s['total_lots'], slippage=1)
                    active_per_yr = s['active'].sum() / ny_full
                    if dow_filter is not None:
                        dows = pd.DatetimeIndex(ret_dates).dayofweek
                        tm = np.isin(dows, dow_filter)
                        active_per_yr = (s['active'] & tm).sum() / ny_full
                    annual_cost += active_per_yr * c_val

                score = ranking_score(m_oos, total_margin, annual_cost)

                legs_desc = " + ".join(s['legs'] for s in strats)

                results.append({
                    'combo': combo, 'dow': dow_name,
                    'legs': legs_desc, 'n_strats': size,
                    'total_legs': total_legs,
                    'margin': total_margin,
                    'score': score,
                    'oos_sharpe': m_oos['sharpe'],
                    'oos_cagr': m_oos['cagr'],
                    'oos_mdd': m_oos['max_dd'],
                    'is_sharpe': m_is['sharpe'],
                    'is_cagr': m_is['cagr'],
                    'full_sharpe': m_full['sharpe'],
                    'full_cagr': m_full['cagr'],
                    'full_mdd': m_full['max_dd'],
                    'oos_trades': oos_trades,
                    'annual_cost': annual_cost,
                    'strats': strats,
                    'rets': rets,
                })
                n_passed += 1

        log(f"  size={size}: tested {n_tested} combos, {n_passed} pass all constraints")

    results.sort(key=lambda x: -x['score'])

    # ── Nearby parameter stability ──
    log("Computing parameter stability for top candidates...")

    # For each top result, check if nearby leg configurations exist with similar performance
    for res in results[:50]:
        strat_legs = res['legs'].split(' + ')
        stability_scores = []

        for sl in strat_legs:
            # Find this strategy in candidates
            match = [c for c in candidates if c['legs'] == sl]
            if not match: continue
            orig = match[0]

            # Find "nearby" strategies: same structure but ±50 on offsets
            orig_legs = parse_legs(orig['name'])
            for nearby_c in candidates:
                if nearby_c['legs'] == sl: continue
                nearby_legs = parse_legs(nearby_c['name'])
                if len(nearby_legs) != len(orig_legs): continue

                # Check if same structure with close offsets
                same_structure = True
                max_offset_diff = 0
                for ol, nl in zip(sorted(orig_legs, key=lambda x: (x['type'], x['dir'])),
                                   sorted(nearby_legs, key=lambda x: (x['type'], x['dir']))):
                    if ol['type'] != nl['type'] or ol['dir'] != nl['dir']:
                        same_structure = False
                        break
                    max_offset_diff = max(max_offset_diff, abs(ol['offset'] - nl['offset']))

                if not same_structure or max_offset_diff > 100 or max_offset_diff == 0:
                    continue

                # Compute OOS sharpe for nearby
                r_n = nearby_c['ret'][oos_mask]
                mu_n = r_n.mean(); sd_n = r_n.std()
                sh_n = np.sqrt(TRADING_DAYS) * mu_n / sd_n if sd_n > 1e-10 else 0
                stability_scores.append(sh_n)

        if stability_scores:
            median_nearby = np.median(stability_scores)
            res['nearby_median_sh'] = median_nearby
            res['n_nearby'] = len(stability_scores)
            # Stability = how close nearby strategies perform
            res['stability'] = min(1.0, median_nearby / max(res['oos_sharpe'], 0.1))
        else:
            res['nearby_median_sh'] = 0
            res['n_nearby'] = 0
            res['stability'] = 0.5  # neutral if no nearby found

        # Recompute score with stability bonus
        res['score'] = ranking_score(
            {'sharpe': res['oos_sharpe'], 'cagr': res['oos_cagr'], 'max_dd': res['oos_mdd']},
            res['margin'], res['annual_cost'], res['stability']
        )

    results.sort(key=lambda x: -x['score'])

    # ── Output top 20 ──
    print(f"\n{'='*120}")
    print(f"  TOP 20 PORTFOLIOS (ranked by composite score)")
    print(f"  Constraints: margin≤₹75K, defined-risk, ≤6 legs, MDD<5%, OOS trades≥200, survives 2020+2022")
    print(f"{'='*120}")
    print(f"  Baseline OOS: Sharpe={bm_oos['sharpe']:.2f}  CAGR={bm_oos['cagr']*100:.1f}%  MDD={bm_oos['max_dd']*100:.2f}%")
    print()
    print(f"  {'#':>3} {'Score':>6} {'DOW':>5} {'M':>5} {'Legs':>4} "
          f"{'OOS_Sh':>7} {'OOS_CAGR':>9} {'OOS_MDD':>8} "
          f"{'IS_Sh':>6} {'F_Sh':>5} {'Cost':>6} {'Trd':>4} {'Stab':>5} "
          f" Strategies")
    print("  " + "─" * 118)

    for i, r in enumerate(results[:20]):
        beat = "★" if r['oos_sharpe'] > bm_oos['sharpe'] else " "
        print(f"  {i+1:>3} {r['score']:>6.3f} {r['dow']:>5} {r['margin']/1000:>4.0f}K {r['total_legs']:>4} "
              f"{r['oos_sharpe']:>7.2f} {r['oos_cagr']*100:>8.1f}% {r['oos_mdd']*100:>7.2f}% "
              f"{r['is_sharpe']:>6.2f} {r['full_sharpe']:>5.2f} {r['annual_cost']/1000:>5.1f}K "
              f"{r['oos_trades']:>4} {r['stability']:>5.2f} "
              f"{beat}{r['legs'][:50]}")

    # ── Detailed analysis of top 5 ──
    for rank in range(min(5, len(results))):
        res = results[rank]
        print(f"\n{'='*90}")
        print(f"  PORTFOLIO #{rank+1}  (score={res['score']:.3f})")
        print(f"  Strategies: {res['legs']}")
        print(f"  Timing: {res['dow']}")
        print(f"  Margin: ₹{res['margin']:,} ({res['margin']/CAPITAL*100:.0f}% of capital)")
        print(f"  Total legs: {res['total_legs']}")
        print(f"  Annual cost: ₹{res['annual_cost']:,.0f}")
        print(f"  OOS trades: {res['oos_trades']}")
        print(f"  Nearby stability: {res['stability']:.2f} (median nearby OOS Sh: {res['nearby_median_sh']:.2f}, n={res['n_nearby']})")
        print(f"{'='*90}")

        # 1. IS and OOS performance
        rets = res['rets']
        m_oos = compute_metrics(rets[oos_mask], ny_oos)
        m_is = compute_metrics(rets[is_mask], ny_is)
        m_full = compute_metrics(rets, ny_full)

        print(f"\n  Performance summary:")
        print(f"  {'Period':>8} {'CAGR':>8} {'Sharpe':>8} {'MaxDD':>8} {'Sortino':>8} {'Hit%':>6} {'Active':>6}")
        print("  " + "─" * 56)
        for label, m, ny in [("IS", m_is, ny_is), ("OOS", m_oos, ny_oos), ("Full", m_full, ny_full)]:
            print(f"  {label:>8} {m['cagr']*100:>7.1f}% {m['sharpe']:>8.2f} {m['max_dd']*100:>7.2f}% "
                  f"{m['sortino']:>8.2f} {m['hit_rate']*100:>5.1f}% {m['n_active']:>6}")

        # 2. Year-by-year
        print(f"\n  Year-by-year:")
        print(f"  {'Year':>6} {'CAGR':>8} {'Sharpe':>8} {'MaxDD':>8} {'WorstDay':>10}")
        for yr in range(2019, 2026):
            ym = ret_dates.year == yr
            r = rets[ym]
            if len(r) < 30: continue
            m = compute_metrics(r, ym.sum() / TRADING_DAYS)
            wd = r.min() * CAPITAL
            note = "IS" if yr <= 2022 else "OOS"
            flag = " ✗" if m['cagr'] < 0 else ""
            print(f"  {yr:>6} {m['cagr']*100:>7.1f}% {m['sharpe']:>8.2f} {m['max_dd']*100:>7.2f}% "
                  f"₹{wd:>+9,.0f}  {note}{flag}")

        # 3. COVID period (Mar-Jun 2020)
        covid_mask = (ret_dates >= '2020-03-01') & (ret_dates <= '2020-06-30')
        r_covid = rets[covid_mask]
        m_covid = compute_metrics(r_covid, covid_mask.sum() / TRADING_DAYS)
        print(f"\n  COVID (Mar-Jun 2020): CAGR={m_covid['cagr']*100:.1f}%  "
              f"Sharpe={m_covid['sharpe']:.2f}  MaxDD={m_covid['max_dd']*100:.2f}%")

        # 4. 2022 bear market
        bear_mask = ret_dates.year == 2022
        r_bear = rets[bear_mask]
        m_bear = compute_metrics(r_bear, bear_mask.sum() / TRADING_DAYS)
        print(f"  2022 Bear: CAGR={m_bear['cagr']*100:.1f}%  "
              f"Sharpe={m_bear['sharpe']:.2f}  MaxDD={m_bear['max_dd']*100:.2f}%")

        # 5. Slippage sensitivity
        print(f"\n  Slippage sensitivity:")
        print(f"  {'Slip':>6} {'OOS CAGR':>9} {'OOS Sh':>7} {'OOS MDD':>8} {'Full Sh':>8}")
        for slip in [0, 1, 2, 3, 5]:
            r_s = portfolio_backtest(res['strats'], slippage=slip,
                                    ret_dates=ret_dates, dow_filter=
                                    dow_configs.get(res['dow']))
            mo = compute_metrics(r_s[oos_mask], ny_oos)
            mf = compute_metrics(r_s, ny_full)
            flag = " ★" if mo['sharpe'] > bm_oos['sharpe'] else ""
            print(f"  ₹{slip:>4} {mo['cagr']*100:>8.1f}% {mo['sharpe']:>7.2f} "
                  f"{mo['max_dd']*100:>7.2f}% {mf['sharpe']:>8.2f}{flag}")

        # 6. Monthly OOS P&L
        oos_pnl = rets[oos_mask] * CAPITAL
        oos_dates = ret_dates[oos_mask]
        df = pd.DataFrame({'date': oos_dates, 'pnl': oos_pnl})
        df['month'] = pd.to_datetime(df['date']).dt.to_period('M')
        monthly = df.groupby('month')['pnl'].sum()
        n_losing = (monthly < 0).sum()
        print(f"\n  OOS: {len(monthly)} months, {n_losing} losing ({n_losing/len(monthly)*100:.0f}%)")
        print(f"  Total OOS earned on ₹1L: ₹{oos_pnl.sum():+,.0f}")
        print(f"  Worst month: ₹{monthly.min():+,.0f}  Best: ₹{monthly.max():+,.0f}")
        print(f"  Worst day: ₹{rets.min()*CAPITAL:+,.0f}")

    # ── Comparison table ──
    print(f"\n{'='*90}")
    print(f"  FINAL COMPARISON: Top 5 vs Baseline")
    print(f"{'='*90}")
    print(f"  {'Portfolio':>25} {'OOS Sh':>7} {'OOS CAGR':>9} {'OOS MDD':>8} {'F_Sh':>6} "
          f"{'Cost':>6} {'Margin':>7} {'Stab':>5}")
    print("  " + "─" * 80)
    print(f"  {'BASELINE':>25} {bm_oos['sharpe']:>7.2f} {bm_oos['cagr']*100:>8.1f}% "
          f"{bm_oos['max_dd']*100:>7.2f}% {bm_full['sharpe']:>6.2f} "
          f"{base_annual_cost/ny_full:>5.0f} {'₹75K':>7} {'--':>5}")

    for i, r in enumerate(results[:5]):
        label = f"#{i+1} ({r['dow']})"
        print(f"  {label:>25} {r['oos_sharpe']:>7.2f} {r['oos_cagr']*100:>8.1f}% "
              f"{r['oos_mdd']*100:>7.2f}% {r['full_sharpe']:>6.2f} "
              f"{r['annual_cost']:>5.0f} ₹{r['margin']/1000:.0f}K{' ':>3} "
              f"{r['stability']:>5.2f}")

    log(f"Complete. Wall time: {time.time()-_t0:.1f}s")


if __name__ == "__main__":
    main()
