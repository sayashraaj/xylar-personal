# Funding Rate Arbitrage — Corrected Analysis
Generated: 2026-06-24

## Critical corrections from v1

1. **Funding convention**: HL uses HOURLY funding (`annual = rate × 8760`), not 8-hourly (`×3×365`). All v1 annualized rates were ~1/3 of reality.
2. **Pagination**: Used broken 500-record cap. Fixed: chunked 80-day windows with `startTime`+`endTime` via `hyperliquid` SDK.
3. **Regime flips kill passive carry**: Funding flips sign every ~2-3 hours on most assets. Each flip forces exit+re-entry = fee hit. The question isn't "what's the average funding?" but "does carry per trade exceed round-trip fees?"
4. **Carry/Fee ratio is the viability metric**: C/F > 1.0 = viable, C/F < 1.0 = fee-dominated. Most assets are fee-dominated.
5. **HIP-3 commodity perps exist**: `xyz:CL`, `xyz:BRENTOIL`, `xyz:GOLD`, `xyz:SILVER`, `xyz:COPPER`, `xyz:NATGAS`, `xyz:PLATINUM`, `xyz:PALLADIUM` — all on the `xyz` builder dex.
6. **HL spot markets are rare**: Only PURR and LINK have both perp AND spot on Hyperliquid. BTC/ETH/SOL/etc. need cross-exchange spot (Binance).

## Data sources
- Hyperliquid SDK (`hyperliquid.info.Info`), chunked 80-day fetches
- 230 main perps + ~190 HIP-3 perps across 10 builder dexes
- Binance USDT-M futures (XAUUSDT, COPPERUSDT, NATGASUSDT, PAXGUSDT)
- Existing arb codebase: `finder.py`, `link.py`, `parameter.py`, `backtest_mcx_v1.py`, `historical_regime_analysis.py`
- Period: Jan 2025 — Jun 2026 (500 days for most; 73-145 days for HIP-3 commodities)

---

## TABLE 1: Crypto perps — funding + regime + simulation

Fee model: HL perp maker 0.015% + HL spot maker 0.040% = 0.055% per side, 0.11% RT.
Entry threshold: 5%/yr annual funding. Exit: hard flip at 1%/yr adverse, or decay when carry ≥ 1.5× RT fee.

```
Asset        Ann Fund%   Sharpe   Flips/d  MedReg  C/F     NetAnnRet%  Trades  Win%   Verdict
─────────────────────────────────────────────────────────────────────────────────────────────────
FARTCOIN     +25.7%      +47.5    0.53     3.0h    1.88x    +3.6%        51    25%    VIABLE
AAVE         +12.5%      +97.5    0.86     2.0h    0.51x    -3.5%        65    15%    Fee-dominated
LINK         +10.6%     +122.3    0.91     2.0h    0.46x    -3.6%        62    15%    Fee-dominated
HYPE         +20.0%      +44.2    1.79     2.0h    0.49x    -6.0%       149     7%    Fee-dominated
PENDLE       +11.1%      +70.8    1.72     2.0h    0.22x   -13.1%       153     5%    Fee-dominated
NEAR         +10.3%      +66.7    1.78     3.0h    0.21x   -13.3%       153     5%    Fee-dominated
LTC           +8.7%      +77.0    1.47     3.0h    0.23x   -10.2%       121     7%    Fee-dominated
DOGE          +8.4%      +68.0    1.50     3.0h    0.27x    -8.3%       104     7%    Fee-dominated
BTC           +7.7%      +57.2    2.04     3.0h    0.16x   -13.7%       150     4%    Fee-dominated
ETH           +6.4%      +58.1    2.35     3.0h    0.13x   -16.9%       177     2%    Fee-dominated
SOL           +1.4%       +7.8    2.39     3.0h    0.16x   -16.4%       179     4%    Fee-dominated
```

## TABLE 2: HIP-3 commodity perps — funding + regime + simulation

Fee model: HL perp 0.035% + MCX hedge 0.012% = 0.047% per side, 0.094% RT.

```
Asset           Ann Fund%   Sharpe   Flips/d  MedReg  C/F     NetAnnRet%  Trades  Win%   Verdict
─────────────────────────────────────────────────────────────────────────────────────────────────────
xyz:NATGAS      +45.7%      +24.1    3.06     3.0h    0.94x    -2.2%      123    14%    ALMOST (C/F ~1)
xyz:COPPER      +27.4%      +41.9    1.82     3.0h    0.74x    -5.6%       76    17%    Close
xyz:PALLADIUM   +36.7%      +44.6    3.53     2.0h    0.45x   -26.4%      102    10%    Fee-dominated
xyz:SILVER      +14.7%      +30.1    1.89     3.0h    0.42x   -11.5%       82    10%    Fee-dominated
xyz:GOLD        +12.4%      +48.9    1.68     2.0h    0.37x    -9.7%       65    12%    Fee-dominated
xyz:PLATINUM    +13.7%      +26.1    4.41     2.0h    0.20x   -38.0%      151     5%    Fee-dominated
xyz:CL           -1.5%       -1.6    2.85     3.0h    0.62x   -12.0%      120    11%    Wrong direction
xyz:BRENTOIL   -14.9%       -9.8    3.84     3.0h    0.65x   -17.7%      109    17%    Wrong direction
```

## TABLE 3: Forex + Index perps

```
xyz:EUR          +4.1%      +53.3    1.76     3.0h    0.19x    -8.1%       42     5%    Not viable
xyz:JPY          -6.4%      -31.1    3.31     2.0h    0.14x   -23.6%      115     3%    Not viable
xyz:GBP          -4.5%      -10.5    2.98     2.0h    0.59x   -12.7%       18    22%    Not viable
xyz:NIFTY        N/A         N/A     N/A      N/A     N/A      N/A          0    N/A    No data (empty book)
```

## TABLE 4: FARTCOIN size sensitivity (the only viable active carry)

C/F ratio is SIZE-INDEPENDENT (proportional fees). Size only matters for minimum-fee constraints.

```
Size       Net PnL    C/F     Ann Ret%   Trades
$100       $4.95      1.88x    +3.6%      51
$1,000     $49.53     1.88x    +3.6%      51
$10,000    $495.25    1.88x    +3.6%      51
$25,000    $1,238     1.88x    +3.6%      51
```

---

## The core problem: regime flips

HL funding flips sign every 2-3 hours on most assets. Each flip forces exit (fee) + re-entry (fee).

```
Breakeven math:
  RT fee = ~0.094% (commodity) to ~0.11% (crypto)
  At 2 flips/day: need ~0.19-0.22% daily carry to break even
  That's 69-80% annualized — only NATGAS (+45.7%) comes close
  
  At 0.5 flips/day (FARTCOIN): need ~0.047-0.055% daily carry
  That's 17-20% annualized — FARTCOIN at +25.7% clears this
```

## Two viable strategy paradigms

### A. Active carry trading (entry/exit on regime)
- Only FARTCOIN is viable at current fee tiers (+3.6% net annual, C/F 1.88x)
- xyz:NATGAS is borderline (C/F 0.94x) — could become viable with fee reduction
- Everything else is fee-dominated
- To make more assets viable: need HL tier upgrade (maker rebates) or higher entry thresholds

### B. Passive carry (hold through flips, accept negative funding periods)
- Don't exit on regime flips → no fee churn
- One-time entry cost only (~0.11%)
- Historical cumulative funding over 500 days:
  - BTC: +36.3%, ETH: +32.7%, AAVE: +47.1%, LTC: +38.1%, NEAR: +45.0%
  - All with 0-2 negative months out of 30
- Expected net: ~8-15% annual after one-time entry/exit
- **RISK**: If market shifts to persistently negative funding, you bleed carry while holding
- **This is the "passive money printer" the user asked about** — but requires conviction that funding stays structurally positive

### C. Spread convergence (backtest_mcx_v1.py pattern)
- Not pure funding carry — trades HL-vs-MCX price spread dislocations
- Enter only when spread is extreme (-$0.30) AND funding is extreme (-10%/yr)
- Respects MCX hours (9am-11:30pm IST), roll windows (16th-22nd monthly), basis risk
- Very selective: 2 trades in 170 days of data for crude oil
- Can extend to GOLD, SILVER, COPPER, NATGAS
- Higher edge per trade, but low frequency

---

## Comparison with existing codebase findings

```
                          Existing codebase         My corrected analysis
─────────────────────────────────────────────────────────────────────────
Funding convention        Hourly (×8760)             Hourly (×8760) ✓
Data fetch                80-day chunked             80-day chunked ✓
Viable crypto             PURR (+10.7% ann)          FARTCOIN (+3.6% ann)
Viable commodity          CL spread arb              NATGAS borderline, CL spread arb
Key metric                C/F ratio                  C/F ratio ✓
Entry threshold           5%/yr                      5%/yr ✓
Fee model                 Tier-0 maker               Tier-0 maker ✓
HL-only arb               LINK (live), PURR          LINK, PURR (only ones with both legs)
Cross-exchange            Not primary focus          Passive carry on Binance+HL
```

## What to explore next

1. **Parameter optimization**: Higher entry thresholds (10%, 20%, 50%/yr) reduce trade count but may improve C/F ratio — run the parameter.py sweep on NATGAS, COPPER, GOLD
2. **Passive vs active**: Backtest "hold forever" strategy properly — just entry cost, no exit on flips, measure DD during negative funding regimes
3. **MCX spread arb extension**: Apply backtest_mcx_v1.py logic to GOLD, SILVER, COPPER, NATGAS (not just CL)
4. **Fee tier impact**: What C/F looks like at maker rebate tiers (HL gives -0.002% to -0.005% rebates at high volume)
5. **Multi-asset portfolio**: Does diversifying across 5-6 assets improve risk-adjusted returns for passive carry?
6. **Gains Network / Synthetix**: Alternative venues with different funding mechanics
7. **Hummingbot integration**: User has hummingbot installed — `v2_funding_rate_arb.py` and `spot_perpetual_arbitrage` strategies exist there
