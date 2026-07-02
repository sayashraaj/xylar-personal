"""
Funding Rate Arbitrage Explorer
===============================
Systematically identifies and evaluates funding rate arbitrage opportunities
across Hyperliquid perps, MCX commodities (via Dhan), and crypto spot markets.

Strategy types explored:
  1. Crypto perp funding arb: Short perp on Hyperliquid + long spot on CEX/DEX
  2. Commodity cross-venue: Short/long perp on Hyperliquid + opposite on MCX
  3. Cross-exchange perp arb: Different funding rates across venues
  4. PAXG-Gold: Hyperliquid PAXG perp vs MCX Gold futures

Usage:
    python funding_rate_explorer.py scan       # scan all opportunities
    python funding_rate_explorer.py deep BTC   # deep dive on specific asset
    python funding_rate_explorer.py backtest   # backtest top opportunities
"""

import requests
import json
import statistics
import datetime
import time
from pathlib import Path
from dataclasses import dataclass, field

CACHE_DIR = Path(__file__).parent / "cache_funding"
CACHE_DIR.mkdir(exist_ok=True)

# ─── Cost Models ──────────────────────────────────────────────────────────

@dataclass
class HyperliquidCosts:
    maker_fee: float = 0.0002    # 0.02% maker
    taker_fee: float = 0.0005    # 0.05% taker
    gas_per_trade: float = 0.0   # negligible on Hyperliquid L1

@dataclass
class CEXSpotCosts:
    maker_fee: float = 0.001     # 0.1% typical CEX
    taker_fee: float = 0.001
    withdrawal_fee_pct: float = 0.0005  # varies by asset

@dataclass
class MCXCosts:
    brokerage_per_lot: float = 20.0       # flat per lot
    stt_sell_pct: float = 0.0001          # 0.01% on sell side
    exchange_txn_pct: float = 0.000026    # MCX
    sebi_pct: float = 0.000001
    gst_pct: float = 0.18                 # on brokerage + txn charges
    stamp_buy_pct: float = 0.00003
    slippage_pct: float = 0.0005          # 0.05%

    def round_trip_cost_pct(self, notional_per_lot: float) -> float:
        brokerage = self.brokerage_per_lot * 2
        stt = notional_per_lot * self.stt_sell_pct
        exchange = notional_per_lot * 2 * self.exchange_txn_pct
        sebi = notional_per_lot * 2 * self.sebi_pct
        gst = (brokerage + exchange + sebi) * self.gst_pct
        stamp = notional_per_lot * self.stamp_buy_pct
        slippage = notional_per_lot * 2 * self.slippage_pct
        total = brokerage + stt + exchange + sebi + gst + stamp + slippage
        return total / notional_per_lot

@dataclass
class MCXContract:
    symbol: str
    lot_size: float
    unit: str
    approx_price_inr: float  # per unit
    margin_pct: float        # SPAN margin %

    @property
    def notional_per_lot(self) -> float:
        return self.lot_size * self.approx_price_inr

MCX_CONTRACTS = {
    "CRUDEOIL":    MCXContract("CRUDEOIL",    100,  "barrel",  6200,   0.09),
    "CRUDEOILM":   MCXContract("CRUDEOILM",   10,   "barrel",  6200,   0.09),
    "GOLD":        MCXContract("GOLD",         100,  "gram",    9600,   0.06),
    "GOLDM":       MCXContract("GOLDM",        10,   "gram",    9600,   0.06),
    "GOLDPETAL":   MCXContract("GOLDPETAL",    1,    "gram",    9600,   0.06),
    "SILVER":      MCXContract("SILVER",       30,   "kg",      96000,  0.07),
    "SILVERM":     MCXContract("SILVERM",      5,    "kg",      96000,  0.07),
    "SILVERMIC":   MCXContract("SILVERMIC",    1,    "kg",      96000,  0.07),
    "NATURALGAS":  MCXContract("NATURALGAS",   1250, "mmBtu",   280,    0.15),
    "COPPER":      MCXContract("COPPER",       2500, "kg",      820,    0.07),
    "ZINC":        MCXContract("ZINC",         5000, "kg",      280,    0.08),
    "LEAD":        MCXContract("LEAD",         5000, "kg",      200,    0.07),
    "NICKEL":      MCXContract("NICKEL",       1500, "kg",      1400,   0.08),
    "ALUMINIUM":   MCXContract("ALUMINIUM",    5000, "kg",      230,    0.07),
}

# Hyperliquid asset → MCX commodity mapping (same underlying)
HL_MCX_MAP = {
    "PAXG": "GOLD",       # PAXG tracks gold price in USD
    # No direct crude oil, silver, natgas perps on Hyperliquid currently
}

# ─── Hyperliquid Data Fetchers ────────────────────────────────────────────

def hl_get_meta():
    cache = CACHE_DIR / "hl_meta.json"
    if cache.exists() and (time.time() - cache.stat().st_mtime) < 3600:
        return json.loads(cache.read_text())
    resp = requests.post("https://api.hyperliquid.xyz/info", json={"type": "metaAndAssetCtxs"})
    data = resp.json()
    cache.write_text(json.dumps(data))
    return data

def hl_get_funding_history(coin: str, start_ts: int = 1704067200) -> list:
    cache = CACHE_DIR / f"hl_funding_{coin}.json"
    if cache.exists() and (time.time() - cache.stat().st_mtime) < 3600:
        return json.loads(cache.read_text())

    all_rates = []
    current_start = start_ts * 1000
    while True:
        resp = requests.post("https://api.hyperliquid.xyz/info", json={
            "type": "fundingHistory",
            "coin": coin,
            "startTime": int(current_start),
        })
        data = resp.json()
        if not data:
            break
        all_rates.extend(data)
        if len(data) < 500:
            break
        current_start = data[-1]["time"] + 1

    cache.write_text(json.dumps(all_rates))
    return all_rates

def hl_get_all_liquid_assets(min_oi_usd: float = 5_000_000):
    data = hl_get_meta()
    universe, ctxs = data[0]["universe"], data[1]
    assets = []
    for u, c in zip(universe, ctxs):
        mark = float(c["markPx"])
        oi_usd = float(c["openInterest"]) * mark
        funding = float(c["funding"])
        if oi_usd >= min_oi_usd:
            assets.append({
                "name": u["name"],
                "mark": mark,
                "oi_usd": oi_usd,
                "funding_8h": funding,
                "annual_funding": funding * 3 * 365,
                "max_leverage": u.get("maxLeverage", 1),
            })
    return sorted(assets, key=lambda x: x["oi_usd"], reverse=True)

# ─── Analysis Functions ───────────────────────────────────────────────────

@dataclass
class FundingStats:
    coin: str
    n_samples: int
    avg_8h: float
    annual_pct: float
    std_8h: float
    sharpe: float
    positive_pct: float
    monthly: dict = field(default_factory=dict)
    negative_months: int = 0
    total_months: int = 0
    min_monthly: float = 0.0
    max_monthly: float = 0.0
    cumulative_pct: float = 0.0

def analyze_funding(coin: str, start_ts: int = 1704067200) -> FundingStats:
    data = hl_get_funding_history(coin, start_ts)
    if not data:
        return FundingStats(coin, 0, 0, 0, 0, 0, 0)

    rates = [float(d["fundingRate"]) for d in data]
    dates = [datetime.datetime.fromtimestamp(d["time"] / 1000) for d in data]

    avg = sum(rates) / len(rates)
    std = statistics.stdev(rates) if len(rates) > 1 else 0
    sharpe = (avg / std) * (3 * 365) ** 0.5 if std > 0 else 0
    annual = avg * 3 * 365 * 100
    pos_pct = sum(1 for r in rates if r > 0) / len(rates) * 100

    monthly = {}
    for d, r in zip(dates, rates):
        key = d.strftime("%Y-%m")
        monthly.setdefault(key, []).append(r)
    monthly_ann = {k: sum(v) / len(v) * 3 * 365 * 100 for k, v in monthly.items()}
    neg_months = sum(1 for v in monthly_ann.values() if v < 0)

    return FundingStats(
        coin=coin, n_samples=len(rates), avg_8h=avg,
        annual_pct=annual, std_8h=std, sharpe=sharpe,
        positive_pct=pos_pct, monthly=monthly_ann,
        negative_months=neg_months, total_months=len(monthly_ann),
        min_monthly=min(monthly_ann.values()) if monthly_ann else 0,
        max_monthly=max(monthly_ann.values()) if monthly_ann else 0,
        cumulative_pct=sum(rates) * 100,
    )

@dataclass
class ArbOpportunity:
    name: str
    strategy_type: str  # "crypto_spot", "commodity_cross", "paxg_gold", "cross_exchange"
    hl_coin: str
    hedge_venue: str
    hedge_instrument: str

    gross_annual_pct: float
    hl_entry_exit_cost_pct: float
    hedge_entry_exit_cost_pct: float
    roll_cost_annual_pct: float     # MCX futures roll cost
    currency_hedge_pct: float       # USD/INR forward cost
    net_annual_pct: float

    capital_required_usd: float
    margin_hl_pct: float
    margin_hedge_pct: float
    total_margin_pct: float

    funding_sharpe: float
    negative_months: int
    total_months: int
    oi_usd: float

    notes: str = ""

def evaluate_crypto_spot_arb(stats: FundingStats, asset_info: dict) -> ArbOpportunity:
    """Long spot on CEX, short perp on Hyperliquid, collect positive funding."""
    hl_costs = HyperliquidCosts()
    spot_costs = CEXSpotCosts()

    # Entry + exit costs (both legs)
    hl_cost = (hl_costs.taker_fee * 2)  # open + close perp
    spot_cost = (spot_costs.taker_fee * 2)  # buy + sell spot

    # Rebalancing cost: assume monthly rebalance
    rebal_annual = (hl_cost + spot_cost) * 12

    # No roll cost, no currency hedge needed (both in USD)
    gross = abs(stats.annual_pct)
    net = gross - rebal_annual * 100  # convert to pct

    # Capital: need 100% for spot + margin for perp
    leverage = min(asset_info.get("max_leverage", 3), 5)
    perp_margin = 1.0 / leverage
    total_margin = 1.0 + perp_margin  # 100% spot + perp margin

    direction = "short_perp_long_spot" if stats.avg_8h > 0 else "long_perp_short_spot"

    return ArbOpportunity(
        name=f"{stats.coin} Crypto Spot Arb ({direction})",
        strategy_type="crypto_spot",
        hl_coin=stats.coin,
        hedge_venue="CEX Spot",
        hedge_instrument=f"{stats.coin}/USDT spot",
        gross_annual_pct=gross,
        hl_entry_exit_cost_pct=hl_cost * 100,
        hedge_entry_exit_cost_pct=spot_cost * 100,
        roll_cost_annual_pct=0,
        currency_hedge_pct=0,
        net_annual_pct=net,
        capital_required_usd=10000,  # example
        margin_hl_pct=perp_margin * 100,
        margin_hedge_pct=100,
        total_margin_pct=total_margin * 100,
        funding_sharpe=stats.sharpe,
        negative_months=stats.negative_months,
        total_months=stats.total_months,
        oi_usd=asset_info.get("oi_usd", 0),
        notes=f"Net return on capital: {net/total_margin:.1f}% (after {total_margin:.0f}% margin)",
    )

def evaluate_paxg_gold_arb(paxg_stats: FundingStats, paxg_info: dict) -> ArbOpportunity:
    """PAXG perp on Hyperliquid vs MCX Gold futures."""
    hl_costs = HyperliquidCosts()
    mcx = MCXCosts()
    gold = MCX_CONTRACTS["GOLDM"]

    hl_cost = hl_costs.taker_fee * 2 * 100
    mcx_cost = mcx.round_trip_cost_pct(gold.notional_per_lot) * 100

    # Roll cost: MCX gold futures roll ~12x/year, contango ~0.3-0.5%/month
    roll_annual = 0.5 * 12  # 6% annual roll cost (contango)

    # Currency hedge: USD/INR forward premium ~1.5-2.5%/year
    fx_hedge = 2.0

    gross = abs(paxg_stats.annual_pct)
    net = gross - mcx_cost * 12 - hl_cost * 12 - roll_annual - fx_hedge

    # PAXG trades at slight premium to gold spot
    # Basis risk: PAXG = tokenized gold, tracks LBMA gold ± 0.1%
    # MCX Gold = INR-denominated gold futures

    return ArbOpportunity(
        name="PAXG-Gold Cross-Venue Arb",
        strategy_type="paxg_gold",
        hl_coin="PAXG",
        hedge_venue="MCX (Dhan)",
        hedge_instrument="GOLDM futures",
        gross_annual_pct=gross,
        hl_entry_exit_cost_pct=hl_cost,
        hedge_entry_exit_cost_pct=mcx_cost,
        roll_cost_annual_pct=roll_annual,
        currency_hedge_pct=fx_hedge,
        net_annual_pct=net,
        capital_required_usd=20000,
        margin_hl_pct=100 / paxg_info.get("max_leverage", 10) * 100,
        margin_hedge_pct=gold.margin_pct * 100,
        total_margin_pct=100 / paxg_info.get("max_leverage", 10) * 100 + gold.margin_pct * 100,
        funding_sharpe=paxg_stats.sharpe,
        negative_months=paxg_stats.negative_months,
        total_months=paxg_stats.total_months,
        oi_usd=paxg_info.get("oi_usd", 0),
        notes="WARNING: Basis risk (PAXG vs MCX gold), currency risk (USD/INR), "
              "MCX hours mismatch (9am-11:30pm IST vs 24/7), monthly roll required. "
              f"MCX Gold notional/lot: ₹{gold.notional_per_lot:,.0f}",
    )

def evaluate_commodity_synthetic(commodity: str, mcx_contract: MCXContract) -> dict:
    """Evaluate if any HL perp can synthetically replicate a commodity exposure."""
    # No direct commodity perps on Hyperliquid except PAXG for gold
    # Could potentially use correlated crypto assets but correlation is unreliable
    return {
        "commodity": commodity,
        "feasible": False,
        "reason": f"No {commodity} perp on Hyperliquid. "
                  "Synthetic replication via correlated crypto is unreliable.",
    }

# ─── Backtest Engine ──────────────────────────────────────────────────────

def backtest_funding_arb(coin: str, start_ts: int = 1704067200,
                         capital: float = 10000, leverage: int = 3):
    """Day-by-day simulation of funding rate arb PnL."""
    data = hl_get_funding_history(coin, start_ts)
    if not data:
        return None

    hl_costs = HyperliquidCosts()
    spot_costs = CEXSpotCosts()

    # Capital allocation: split between spot and perp margin
    perp_margin_pct = 1.0 / leverage
    spot_alloc = capital / (1 + perp_margin_pct)
    perp_alloc = capital - spot_alloc
    position_size = spot_alloc  # notional

    # Entry costs
    entry_cost = position_size * (hl_costs.taker_fee + spot_costs.taker_fee)
    equity = capital - entry_cost

    daily_pnl = []
    dates = []
    current_day = None
    day_funding = 0

    for d in data:
        dt = datetime.datetime.fromtimestamp(d["time"] / 1000)
        day = dt.date()
        rate = float(d["fundingRate"])

        if current_day != day:
            if current_day is not None:
                # Funding earned = position_size * sum of 8h rates for the day
                pnl = position_size * day_funding
                equity += pnl
                daily_pnl.append(pnl)
                dates.append(current_day)
            current_day = day
            day_funding = rate
        else:
            day_funding += rate

    # Last day
    if day_funding != 0:
        pnl = position_size * day_funding
        equity += pnl
        daily_pnl.append(pnl)
        dates.append(current_day)

    # Exit costs
    exit_cost = position_size * (hl_costs.taker_fee + spot_costs.taker_fee)
    equity -= exit_cost

    if not daily_pnl:
        return None

    total_return = (equity - capital) / capital
    n_days = len(daily_pnl)
    annual_factor = 365 / n_days if n_days > 0 else 1
    annualized = (1 + total_return) ** annual_factor - 1

    avg_daily = sum(daily_pnl) / len(daily_pnl)
    std_daily = statistics.stdev(daily_pnl) if len(daily_pnl) > 1 else 0
    sharpe = (avg_daily / std_daily) * 365 ** 0.5 if std_daily > 0 else 0

    # Max drawdown
    peak = capital
    max_dd = 0
    running = capital
    for p in daily_pnl:
        running += p
        peak = max(peak, running)
        dd = (running - peak) / peak
        max_dd = min(max_dd, dd)

    # Monthly PnL
    monthly = {}
    for dt, pnl in zip(dates, daily_pnl):
        key = dt.strftime("%Y-%m")
        monthly[key] = monthly.get(key, 0) + pnl

    return {
        "coin": coin,
        "capital": capital,
        "leverage": leverage,
        "n_days": n_days,
        "total_return_pct": total_return * 100,
        "annualized_pct": annualized * 100,
        "sharpe": sharpe,
        "max_dd_pct": max_dd * 100,
        "entry_exit_cost": entry_cost + exit_cost,
        "final_equity": equity,
        "monthly_pnl": monthly,
        "daily_pnl": daily_pnl,
        "avg_daily_pnl": avg_daily,
        "worst_day": min(daily_pnl),
        "best_day": max(daily_pnl),
        "negative_days_pct": sum(1 for p in daily_pnl if p < 0) / len(daily_pnl) * 100,
    }

# ─── Main Scanner ─────────────────────────────────────────────────────────

def scan_all():
    print("=" * 90)
    print("FUNDING RATE ARBITRAGE SCANNER")
    print("=" * 90)

    # 1. Get all liquid Hyperliquid assets
    print("\n[1] Fetching Hyperliquid liquid assets (OI > $5M)...")
    assets = hl_get_all_liquid_assets(min_oi_usd=5_000_000)
    print(f"    Found {len(assets)} liquid assets")

    # 2. Analyze funding history for each
    print("\n[2] Analyzing historical funding rates...")
    all_stats = []
    for a in assets:
        stats = analyze_funding(a["name"])
        if stats.n_samples > 0:
            all_stats.append((stats, a))
            print(f"    {a['name']:10s} | {stats.n_samples:5d} samples | "
                  f"annual={stats.annual_pct:+6.1f}% | sharpe={stats.sharpe:+6.1f} | "
                  f"neg_months={stats.negative_months}/{stats.total_months}")

    # 3. Rank by funding Sharpe
    all_stats.sort(key=lambda x: abs(x[0].sharpe), reverse=True)

    # 4. Generate opportunities
    print("\n" + "=" * 90)
    print("OPPORTUNITY RANKING — CRYPTO SPOT ARB (short perp + long spot)")
    print("=" * 90)
    print(f"\n{'Rank':>4} | {'Asset':10s} | {'Gross%':>7s} | {'Net%':>7s} | "
          f"{'ROC%':>7s} | {'Sharpe':>7s} | {'Neg Mo':>6s} | {'OI ($)':>15s}")
    print("-" * 85)

    opportunities = []
    for i, (stats, info) in enumerate(all_stats[:30]):
        if stats.avg_8h > 0:  # positive funding = short perp + long spot
            opp = evaluate_crypto_spot_arb(stats, info)
            roc = opp.net_annual_pct / opp.total_margin_pct * 100
            opportunities.append((opp, roc))
            print(f"{i+1:4d} | {opp.hl_coin:10s} | {opp.gross_annual_pct:+6.1f}% | "
                  f"{opp.net_annual_pct:+6.1f}% | {roc:+6.1f}% | "
                  f"{opp.funding_sharpe:+6.1f} | {opp.negative_months:3d}/{opp.total_months:2d} | "
                  f"${opp.oi_usd:>14,.0f}")

    # 5. PAXG-Gold cross-venue
    print("\n" + "=" * 90)
    print("PAXG-GOLD CROSS-VENUE ARB (Hyperliquid PAXG perp vs MCX Gold)")
    print("=" * 90)
    paxg_stats = analyze_funding("PAXG")
    paxg_info = next((a for a in assets if a["name"] == "PAXG"), {"oi_usd": 0, "max_leverage": 10})
    paxg_opp = evaluate_paxg_gold_arb(paxg_stats, paxg_info)
    print(f"\n  Gross funding:        {paxg_opp.gross_annual_pct:+.1f}%")
    print(f"  HL trade costs (ann): -{paxg_opp.hl_entry_exit_cost_pct * 12:.1f}%")
    print(f"  MCX trade costs (ann):  -{paxg_opp.hedge_entry_exit_cost_pct * 12:.1f}%")
    print(f"  MCX roll cost (ann):  -{paxg_opp.roll_cost_annual_pct:.1f}%")
    print(f"  USD/INR hedge (ann):  -{paxg_opp.currency_hedge_pct:.1f}%")
    print(f"  NET annual:           {paxg_opp.net_annual_pct:+.1f}%")
    print(f"  Funding Sharpe:       {paxg_opp.funding_sharpe:+.1f}")
    print(f"  {paxg_opp.notes}")

    # 6. Other commodity checks
    print("\n" + "=" * 90)
    print("OTHER COMMODITY CROSS-VENUE OPPORTUNITIES")
    print("=" * 90)
    for commodity in ["CRUDEOIL", "SILVER", "NATURALGAS", "COPPER", "NICKEL"]:
        result = evaluate_commodity_synthetic(commodity, MCX_CONTRACTS.get(commodity))
        print(f"\n  {result['commodity']:15s}: {'FEASIBLE' if result['feasible'] else 'NOT FEASIBLE'}")
        print(f"    {result['reason']}")

    # 7. Negative funding opportunities (long perp + short spot)
    print("\n" + "=" * 90)
    print("NEGATIVE FUNDING ASSETS (long perp + short spot via borrowing)")
    print("=" * 90)
    neg_stats = [(s, a) for s, a in all_stats if s.avg_8h < 0 and abs(s.sharpe) > 5]
    if neg_stats:
        for stats, info in neg_stats[:10]:
            print(f"  {stats.coin:10s} | annual={stats.annual_pct:+6.1f}% | "
                  f"sharpe={stats.sharpe:+6.1f} | OI=${info['oi_usd']:,.0f}")
            print(f"    Strategy: Long {stats.coin} perp + short spot (borrow & sell)")
            print(f"    Note: Requires ability to borrow {stats.coin} for shorting spot")
    else:
        print("  No liquid assets with persistently negative funding found.")

    return opportunities, paxg_opp

def deep_dive(coin: str):
    print(f"\n{'='*90}")
    print(f"DEEP DIVE: {coin}")
    print(f"{'='*90}")

    stats = analyze_funding(coin)
    if stats.n_samples == 0:
        print(f"No funding data for {coin}")
        return

    print(f"\n  Samples:     {stats.n_samples}")
    print(f"  Avg 8h:      {stats.avg_8h*100:+.4f}%")
    print(f"  Annual:      {stats.annual_pct:+.1f}%")
    print(f"  Std 8h:      {stats.std_8h*100:.4f}%")
    print(f"  Sharpe:      {stats.sharpe:+.1f}")
    print(f"  Positive %:  {stats.positive_pct:.0f}%")
    print(f"  Cumulative:  {stats.cumulative_pct:+.2f}%")
    print(f"  Neg months:  {stats.negative_months}/{stats.total_months}")

    print(f"\n  Monthly breakdown:")
    for m in sorted(stats.monthly):
        bar = "█" * int(abs(stats.monthly[m]) / 2) if stats.monthly[m] > 0 else ""
        neg = "░" * int(abs(stats.monthly[m]) / 2) if stats.monthly[m] < 0 else ""
        print(f"    {m}: {stats.monthly[m]:+6.1f}% {'':2s}{bar}{neg}")

    # Backtest
    print(f"\n  Backtest ($10K capital, 3x leverage on perp):")
    bt = backtest_funding_arb(coin, capital=10000, leverage=3)
    if bt:
        print(f"    Duration:       {bt['n_days']} days")
        print(f"    Total return:   {bt['total_return_pct']:+.2f}%")
        print(f"    Annualized:     {bt['annualized_pct']:+.2f}%")
        print(f"    Sharpe:         {bt['sharpe']:+.2f}")
        print(f"    Max drawdown:   {bt['max_dd_pct']:.2f}%")
        print(f"    Worst day P&L:  ${bt['worst_day']:+.2f}")
        print(f"    Best day P&L:   ${bt['best_day']:+.2f}")
        print(f"    Negative days:  {bt['negative_days_pct']:.0f}%")
        print(f"    Entry+exit fee: ${bt['entry_exit_cost']:.2f}")
        print(f"    Final equity:   ${bt['final_equity']:,.2f}")

        print(f"\n    Monthly P&L:")
        for m in sorted(bt["monthly_pnl"]):
            pnl = bt["monthly_pnl"][m]
            print(f"      {m}: ${pnl:+8.2f}")

def backtest_top():
    print("=" * 90)
    print("BACKTEST: TOP FUNDING ARB OPPORTUNITIES")
    print("=" * 90)

    top_coins = ["BTC", "ETH", "SOL", "HYPE", "TAO", "FARTCOIN", "LINK", "WLD", "PAXG", "ZEC"]

    results = []
    for coin in top_coins:
        bt = backtest_funding_arb(coin, capital=10000, leverage=3)
        if bt:
            results.append(bt)
            print(f"\n  {coin:10s} | {bt['n_days']:4d}d | return={bt['total_return_pct']:+6.2f}% | "
                  f"annual={bt['annualized_pct']:+6.1f}% | sharpe={bt['sharpe']:+5.1f} | "
                  f"maxDD={bt['max_dd_pct']:+5.2f}% | neg_days={bt['negative_days_pct']:.0f}%")

    # Portfolio: equal-weight top 5 by Sharpe
    results.sort(key=lambda x: x["sharpe"], reverse=True)
    if len(results) >= 3:
        print(f"\n{'='*90}")
        print("EQUAL-WEIGHT PORTFOLIO (top 5 by Sharpe)")
        print(f"{'='*90}")
        top5 = results[:5]
        print(f"  Assets: {', '.join(r['coin'] for r in top5)}")

        # Combine daily PnL (aligned by index since lengths differ)
        min_days = min(len(r["daily_pnl"]) for r in top5)
        portfolio_daily = []
        for i in range(min_days):
            day_total = sum(r["daily_pnl"][i] for r in top5) / len(top5)
            portfolio_daily.append(day_total)

        capital = 10000
        total_return = sum(portfolio_daily) / capital
        annual = (1 + total_return) ** (365 / min_days) - 1
        avg_d = sum(portfolio_daily) / len(portfolio_daily)
        std_d = statistics.stdev(portfolio_daily) if len(portfolio_daily) > 1 else 0
        port_sharpe = (avg_d / std_d) * 365 ** 0.5 if std_d > 0 else 0

        peak = capital
        max_dd = 0
        running = capital
        for p in portfolio_daily:
            running += p
            peak = max(peak, running)
            dd = (running - peak) / peak
            max_dd = min(max_dd, dd)

        print(f"  Days:         {min_days}")
        print(f"  Total return: {total_return*100:+.2f}%")
        print(f"  Annualized:   {annual*100:+.1f}%")
        print(f"  Sharpe:       {port_sharpe:+.1f}")
        print(f"  Max DD:       {max_dd*100:.2f}%")

if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "scan"

    if cmd == "scan":
        scan_all()
    elif cmd == "deep":
        coin = sys.argv[2] if len(sys.argv) > 2 else "BTC"
        deep_dive(coin)
    elif cmd == "backtest":
        backtest_top()
    else:
        print(f"Unknown command: {cmd}")
        print("Usage: python funding_rate_explorer.py [scan|deep <COIN>|backtest]")
