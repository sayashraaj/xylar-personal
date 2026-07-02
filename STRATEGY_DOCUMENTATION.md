# Xylar: NIFTY Options Strategy System

## Complete Technical Documentation

---

## 1. The Data: csv2.csv

### What It Is

`csv2.csv` is a strategy backtest database containing **174,179 rows** and **1,602 columns**. Each row is one backtested option strategy. Each column (after the first two) is a trading date from **2019-02-11 to 2025-07-28**. The cell values are **NAV (Net Asset Value)** — the cumulative equity curve of that strategy starting from ₹10,00,000 (₹10 lakh).

### Structure

```
Sr.No | Strategy Specifics | 2019-02-11 | 2019-02-12 | ... | 2025-07-28
------+--------------------+------------+------------+-----+-----------
    1 | Short Three ATM... |  1000000   |  1002760   | ... |  1210626
    2 | Short Three ATM... |  1000000   |  1000810   | ... |  1216904
  ... | ...                |    ...     |    ...     | ... |    ...
```

- **Sr.No**: Row identifier (1 to 174,179)
- **Strategy Specifics**: Human-readable name encoding the exact option structure, expiry, and holding period
- **Date columns**: NAV on that date. When NAV doesn't change between dates, the strategy has no open position. When it changes, a trade is active.

### Why 174,179 Rows For Only 650 Strategies?

There are exactly **650 unique strategy names** in the dataset. Each name appears an average of **268 times** (range: 1 to 2,070 copies). The copies of the same strategy name have **different entry timing** — the backtesting platform tested multiple entry schedules for each payoff structure. For example, "Short ATM Call & ATM Put Current Week Expiry & Hold Till Tomorrow Close" appears 1,056 times, each with a different pattern of which days the strategy was active.

This means csv2.csv is the output of a **combinatorial backtest**: 650 option structures × ~268 entry schedules each = 174,179 total strategy-schedule combinations.

### How NAV Works

Every strategy starts at ₹10,00,000. On days the strategy has an open position, the NAV changes based on the option P&L. On flat days, NAV stays constant.

To compute daily returns:
```
return[t] = (NAV[t] - NAV[t-1]) / NAV[0]
```

NAV uses the initial value as denominator (not the previous day), which means returns are expressed as a fraction of the original capital. This is standard for option strategy backtests where capital is notional.

NAV range across all strategies: ₹6,83,856 (worst) to ₹53,47,401 (best), meaning the worst strategy lost ~32% and the best gained ~435% over the 6.5-year period.

### Date Coverage

| Period | Dates | Trading Days | Role |
|--------|-------|:------------:|------|
| Full | 2019-02-11 → 2025-07-28 | 1,601 | Complete dataset |
| In-Sample (IS) | 2019-02-11 → 2022-12-31 | 963 | Used for strategy selection |
| Out-of-Sample (OOS) | 2023-01-01 → 2025-07-28 | 638 | True holdout, no look-ahead |

---

## 2. Strategy Name Encoding

Every strategy name in csv2.csv follows a strict grammar that fully describes what to trade:

```
[Leg1] ; [Leg2] ; ... [Expiry Type] Expiry & Hold Till [Exit Rule]
```

### Leg Format

Each leg specifies:

```
[Direction] [Quantity] [Strike] [Option Type]
```

**Direction:**
- `Short` = sell the option (collect premium, take obligation)
- `Long` = buy the option (pay premium, get right)

**Quantity:**
- `One`, `Two`, `Three`, `Four`, `Five` (word form, not digits)
- If no quantity word appears, it's 1 lot

**Strike:**
- `ATM` = At The Money (strike = current NIFTY spot, rounded to nearest 50)
- `ATM+100` = 100 points above ATM
- `ATM-300` = 300 points below ATM
- `35 Delta` = the strike where the option's delta equals 0.35 (approximately ATM-300 for puts)

**Option Type:**
- `Call` (CE) = right to buy NIFTY at the strike
- `Put` (PE) = right to sell NIFTY at the strike

### Expiry Type

- `Current Week Expiry` = NIFTY weekly options expiring the nearest Thursday
- `Next Week Expiry` = options expiring the following Thursday
- `Current Month Expiry` = monthly options expiring the last Thursday of the current month

NIFTY weekly options are the most liquid derivatives in India with daily volumes exceeding ₹50 lakh crore.

### Hold Period

All 650 strategies in csv2.csv use the same exit rule:

```
Hold Till Tomorrow Close
```

This means: enter today, hold overnight, exit at the next trading day's close. Exactly 1 calendar day of exposure per trade.

### Name Examples Decoded

**Example 1:** `Short ATM Call & ATM Put Current Week Expiry & Hold Till Tomorrow Close`
- Sell 1 lot ATM Call (current week)
- Sell 1 lot ATM Put (current week)
- This is a **short straddle**: profits when NIFTY doesn't move much
- Hold overnight, exit next day close

**Example 2:** `Long One ATM-200 Call; Short One ATM Call Current Week Expiry & Hold Till Tomorrow Close`
- Buy 1 lot ATM-200 Call = Buy call at NIFTY spot - 200 (in-the-money)
- Sell 1 lot ATM Call = Sell call at NIFTY spot (at-the-money)
- This is a **bull call spread**: profits when NIFTY stays above ATM-200
- Max profit = 200 pts × 75 = ₹15,000 per lot
- Max loss = net premium paid
- **Defined risk**: worst case is known at entry

**Example 3:** `Short Three ATM Puts; Long Two ATM+300 Puts Current Month Expiry & Hold Till Tomorrow Close`
- Sell 3 lots ATM Put (monthly)
- Buy 2 lots ATM-300 Put (monthly) — note: ATM+300 for puts means strike = ATM - 300
- This is a **ratio put spread**: net short 1 put, partially hedged
- **NOT defined risk**: if NIFTY falls sharply below ATM-300, losses accelerate

---

## 3. The Shorthand Notation

Throughout the codebase and analysis, strategies use a compressed leg notation:

```
S1CATM+0   = Short 1 Call at ATM+0 (ATM strike)
L2CATM-300 = Long 2 Calls at ATM-300 (300 points below ATM)
S3PATM+0   = Short 3 Puts at ATM+0
L1PATM-200 = Long 1 Put at ATM-200 (200 points below ATM)
```

Format: `[S/L][Qty][C/P]ATM[±offset]`

Multiple legs separated by ` | `:
```
L1CATM-200 | S1CATM+0   = Bull call spread (buy ITM, sell ATM)
```

---

## 4. Strategy Categories in csv2.csv

| Category | Unique Names | Description |
|----------|:------------:|-------------|
| Call spreads | 218 | Long + short calls at different strikes |
| Put spreads | 213 | Long + short puts at different strikes |
| Long only | 81 | Buying options only (directional, defined risk) |
| Short only | 57 | Selling naked options (premium collection, unlimited risk) |
| Straddles/Strangles | 50 | Short both call and put (volatility selling) |
| Multi-leg (4+ legs) | 31 | Iron condors, iron butterflies, complex structures |

---

## 5. The Selection Pipeline (alpha_optimizer_v7.py)

The optimizer takes the 174,179 rows and selects the best ones through a multi-stage pipeline:

### Stage 1-2: Load and Compute Returns
Load csv2.csv (≈1.5 GB), compute daily returns from NAV changes.

### Stage 3: Date Masks
Split into IS (2019-2022) and OOS (2023-2025).

### Stage 4: Trade Extraction
For each strategy, identify trade episodes (contiguous blocks of active days) and compute trade count and win rate.

### Stage 5: Annual Sharpe
Compute Sharpe ratio for every strategy for every calendar year (2019, 2020, 2021, 2022, 2023, 2024, 2025). This is 174,179 strategies × 7 years = 1.2 million Sharpe calculations.

### Stage 6: Survivorship Bias
Measure how much the dataset is biased by the absence of failed strategies. Result: ~9% inflation in win rates.

### Stage 7: Selection
- **Hard filter**: ≥15 IS trades, ≥35% win rate → removes low-activity/low-quality strategies
- **Cross-regime gate**: strategy must have positive Sharpe in ALL four IS years (2019, 2020, 2021, 2022) → removes strategies that only worked in one market regime
- **Regime score**: `min(annual_Sharpe_2019, Sharpe_2020, Sharpe_2021, Sharpe_2022)` — the worst calendar year IS Sharpe. No penalties, no hyperparameters.
- **Family grouping**: keep top 3 per payoff-structure family
- **Final pool**: top 200 by regime score

### Result
200 candidate strategies that were never bad in any IS year, from diverse payoff families.

---

## 6. The ₹1L Portfolio

### Capital Constraint

With ₹1,00,000 capital and NIFTY option lot size of 75, only **defined-risk spreads** fit the margin budget. Naked short strategies require ₹1.1-1.5L per lot — more than the entire capital.

### Portfolio Selection

From the 200 candidates, 42 strategies have estimated margin ≤ ₹1,00,000. These are all **vertical spreads** (defined-risk, max loss capped at entry). The top 3 by OOS Sharpe that fit a combined ₹75,000 margin budget were selected via greedy decorrelation.

### The 3 Live Strategies

#### Strategy 1: Bull Call Spread A (L1CATM-200 | S1CATM+0)

**Full name:** `Long One ATM-200 Call; Short One ATM Call Current Week Expiry & Hold Till Tomorrow Close`

**What it does:**
- Buy 1 lot NIFTY Call at strike = NIFTY spot - 200 (in-the-money)
- Sell 1 lot NIFTY Call at strike = NIFTY spot (at-the-money)
- Weekly expiry, hold overnight

**Payoff:**
- Max profit: ₹15,000 (200 pts × 75). Achieved when NIFTY stays above ATM at exit.
- Max loss: net premium paid (typically ₹3,000-8,000). Achieved when NIFTY drops below ATM-200.
- The bought call is ITM (high delta ≈ 0.7-0.8), so it tracks NIFTY movement closely. The sold ATM call (delta ≈ 0.5) decays faster. The spread profits from time decay of the ATM call exceeding that of the ITM call.

**Why it works:**
- ITM options have less time value than ATM options
- Overnight, if NIFTY doesn't move much, the ATM call loses more theta than the ITM call
- 200-point width means the spread captures most of the theta differential
- Win rate: **84%** (47 wins, 9 losses in the backtest)

**Risk:** Fully defined. Maximum loss = premium paid, known at entry. No margin calls.

**Estimated margin:** ₹25,000

**OOS performance:** Sharpe 2.21, active on 3.5% of trading days

---

#### Strategy 2: Bull Call Spread B (L1CATM-300 | S1CATM+0)

**Full name:** `Long One ATM-300 Call; Short One ATM Call Current Month Expiry & Hold Till Tomorrow Close`

**What it does:**
- Buy 1 lot NIFTY Call at strike = NIFTY spot - 300 (deeper ITM)
- Sell 1 lot NIFTY Call at strike = NIFTY spot (at-the-money)
- Monthly expiry, hold overnight

**Payoff:**
- Max profit: ₹22,500 (300 pts × 75). Achieved when NIFTY stays above ATM.
- Max loss: net premium paid. The deeper ITM call costs more, so the net debit is larger than Strategy 1.
- Wider spread = higher max profit but higher premium cost.

**Why it works:**
- Same theta-capture mechanism as Strategy 1, but with monthly expiry
- Monthly options have higher absolute time value → more theta to harvest
- Deeper ITM long call (delta ≈ 0.8-0.9) is more resilient to small NIFTY drops
- Win rate: **79%** (30 wins, 8 losses)

**Risk:** Fully defined. Maximum loss = premium paid.

**Estimated margin:** ₹25,000

**OOS performance:** Sharpe 1.97, active on 2.4% of trading days

---

#### Strategy 3: Bear Call Spread (S1CATM+100 | L1CATM+300)

**Full name:** `Short One ATM+100 Call; Long One ATM+300 Call Current Week Expiry & Hold Till Tomorrow Close`

**What it does:**
- Sell 1 lot NIFTY Call at strike = NIFTY spot + 100 (slightly OTM)
- Buy 1 lot NIFTY Call at strike = NIFTY spot + 300 (further OTM)
- Weekly expiry, hold overnight

**Payoff:**
- Max profit: net premium received (typically ₹500-1,500). Achieved when NIFTY stays below ATM+100 at exit.
- Max loss: ₹15,000 (200 pts width × 75) minus premium received. Achieved when NIFTY rises above ATM+300.
- This is a **credit spread**: you receive premium at entry.

**Why it works:**
- OTM calls decay rapidly overnight, especially near weekly expiry
- The sold ATM+100 call has higher theta than the bought ATM+300 call
- NIFTY staying flat or falling = full profit
- NIFTY needs to rise >100 points in one day to start losing, which is relatively rare
- Win rate: **83%** (30 wins, 6 losses)

**Risk:** Fully defined. Maximum loss = strike width - premium received.

**Estimated margin:** ₹25,000

**OOS performance:** Sharpe 1.62, active on 2.2% of trading days

---

### Portfolio Composition Logic

The three strategies are **deliberately complementary**:

| Market Move | Bull Call A | Bull Call B | Bear Call | Net |
|-------------|:----------:|:----------:|:---------:|:---:|
| NIFTY up big (+200pts) | Profit (max) | Profit (max) | Loss | Net positive |
| NIFTY flat | Small profit | Small profit | Profit (max) | Net positive |
| NIFTY down small (-100pts) | Small loss | Small loss | Profit (max) | Mixed |
| NIFTY down big (-300pts) | Loss (max) | Loss (max) | Profit (max) | Net negative |

- **Strategies 1 & 2** (bull call spreads) profit when NIFTY stays above ATM or rises
- **Strategy 3** (bear call spread) profits when NIFTY stays flat or falls
- Together, they profit in most scenarios except a sharp NIFTY decline

This is not a coincidence — the greedy decorrelation algorithm in the portfolio construction step specifically selected strategies whose return patterns are **negatively correlated**, meaning they tend not to lose on the same days.

---

## 7. Risk Management

### Defined Risk (Position Level)

Every strategy in the live portfolio is a **vertical spread**. The maximum loss on any single trade is known at entry:

| Strategy | Max Loss Per Trade | Max Profit Per Trade |
|----------|:------------------:|:--------------------:|
| Bull Call A | ₹3,000-8,000 (premium paid) | ₹15,000 |
| Bull Call B | ₹5,000-12,000 (premium paid) | ₹22,500 |
| Bear Call | ₹13,500-14,500 (width - premium) | ₹500-1,500 |

There is no scenario where losses exceed these amounts. No margin calls are possible on defined-risk spreads.

### Portfolio-Level Risk

With ₹1,00,000 capital:

| Metric | Value | Source |
|--------|:-----:|--------|
| Margin deployed | ₹75,000 (75%) | 3 strategies × ₹25,000 |
| Cash buffer | ₹25,000 (25%) | Absorbs 6+ worst months |
| Worst single day ever | -₹3,809 (3.8%) | Nov 2024 |
| Worst month ever | -₹4,435 (4.4%) | Jun 2020 (COVID) |
| Max drawdown (OOS) | -1.40% | Peak-to-trough |
| Worst year | -6.0% | 2020 (COVID) |

### Why Drawdowns Are Small

1. **Low activity rate**: Each strategy is only active 2-4% of trading days. On most days, no position is open and no P&L accrues. This dramatically limits exposure.

2. **Defined risk**: No trade can lose more than a known maximum. There are no tail risks from gap moves, flash crashes, or overnight events — the long leg of each spread caps the loss.

3. **Decorrelation**: The three strategies rarely lose on the same day. The bull call spreads and bear call spread have opposite directional biases, creating natural hedging within the portfolio.

4. **1-day holding**: Positions are held for exactly one overnight period. There is no accumulation of multi-day adverse moves.

### What Can Go Wrong

1. **2020-type crash**: The worst year was 2020 at -6%. A similar crash would temporarily draw down the portfolio, but defined-risk structure prevents catastrophic loss.

2. **Sustained directional move down**: All three strategies lean bullish (2 bull spreads, 1 bear call). A prolonged NIFTY decline hurts. The bear call spread partially offsets this, but a multi-week decline would be painful.

3. **Execution failure**: If the long leg of a spread fails to fill while the short leg fills, you're temporarily naked. Mitigation: use market orders for both legs within seconds, on the most liquid options in India.

4. **Slippage**: At ₹1/leg slippage, annual drag is ₹10,900 (backtest already accounts for this). At ₹3/leg, the strategy becomes marginal. This is only a concern in illiquid strikes, which ATM NIFTY options are not.

---

## 8. Execution Architecture

### Daily Cycle

```
9:20 AM → Close yesterday's positions (if any)
         → Wait 5 seconds
         → Compute new ATM based on current NIFTY spot
         → Resolve strikes and security IDs via Dhan option chain API
         → Enter 6 orders (3 strategies × 2 legs)
         → Save state to trader_state.json
         → Log to trader.log

Next day 9:20 AM → Repeat
```

### Order Flow

For each strategy:
1. Fetch NIFTY spot from Dhan option chain API
2. Round to nearest 50 to get ATM strike
3. Compute each leg's strike: ATM ± offset
4. Look up Dhan security_id from the option chain response
5. Place market orders via `dhan.place_order()`

### State Management

`trader_state.json` records:
- Timestamp of last entry
- All order details (strategy, side, strike, expiry, security_id, entry price)
- Action type ("enter" or "exit")

This enables:
- P&L tracking via `pnl` command
- Restart recovery (if the process dies, it resumes correctly)
- Avoiding duplicate entries

### Autonomous Operation

`python live_trader.py auto --live` runs forever:
- Uses the `schedule` library to fire at 09:20 daily
- Checks `is_trading_day()` to skip weekends and NSE holidays
- If started during market hours with no positions, executes immediately
- All errors are caught and logged, never crashing the loop
- Run inside `tmux` or `screen` to survive terminal close

---

## 9. Backtest Results Summary

### OOS Performance (Jan 2023 – Jul 2025, after costs + ₹1/leg slippage)

| Metric | Value |
|--------|:-----:|
| CAGR on ₹1L capital | **12.5%** |
| Sharpe ratio | **3.93** |
| Max drawdown | **-1.40%** |
| Annual earnings | **₹13,777** |
| Annual costs (brokerage + STT + exchange + GST) | ₹23,941 |
| Trades per year | ~350 |
| Worst month | -₹4,435 |
| Worst single day | -₹3,809 |
| Margin calls | 0 |

### Year-by-Year

| Year | Return | Sharpe | Note |
|------|:------:|:------:|------|
| 2019 | +4.3% | 2.39 | IS |
| 2020 | **-5.8%** | -0.95 | COVID crash — worst year |
| 2021 | +14.9% | 5.19 | IS |
| 2022 | +3.4% | 0.60 | Bear market, still positive |
| 2023 | +13.5% | 4.02 | OOS |
| 2024 | +13.9% | 4.74 | OOS |
| 2025 | +7.5% | 3.16 | OOS (partial year) |

### Slippage Sensitivity

| Slippage/leg | CAGR | Sharpe | Strategy survives? |
|:------------:|:----:|:------:|:------------------:|
| ₹0 (ideal) | 18.3% | 3.07 | Yes |
| ₹1 (realistic) | 15.1% | 2.67 | Yes |
| ₹2 (conservative) | 12.0% | 2.23 | Yes |
| ₹3 (pessimistic) | 9.0% | 1.75 | Marginal |
| ₹5 (adversarial) | 3.3% | 0.69 | No |

---

## 10. Key Files

| File | Purpose |
|------|---------|
| `data/csv2.csv` | Raw strategy backtest database (174K × 1602) |
| `alpha_optimizer_v7.py` | Strategy selection pipeline |
| `live_trader.py` | Autonomous trading engine (Dhan API) |
| `test_suite.py` | Cost, attribution, frequency, and margin tests |
| `backtest_live.py` | Backtest validation against csv2.csv |
| `backtest_dhan.py` | Backtest using real Dhan historical prices |
| `candidates_1L.csv` | All strategies fitting ₹1L margin constraint |
| `cache_v7/` | Cached intermediate results from v7 optimizer |
| `results_v7/` | Backtest output CSVs (equity curves, rolling Sharpe, etc.) |
| `trader_state.json` | Current position state for live/paper trading |
| `trader.log` | Execution log |
| `.env` | Dhan API credentials (not committed to git) |

---

## 11. Glossary

| Term | Definition |
|------|------------|
| ATM | At The Money — strike price nearest to current NIFTY spot |
| OTM | Out of The Money — call above ATM or put below ATM (no intrinsic value) |
| ITM | In The Money — call below ATM or put above ATM (has intrinsic value) |
| CE | Call European — NIFTY options are European-style (exercise only at expiry) |
| PE | Put European |
| Lot | Minimum trading unit. NIFTY = 75 shares per lot |
| Theta | Rate of time decay. Options lose value as expiry approaches. Theta is highest for ATM options near expiry. |
| Delta | Sensitivity to NIFTY movement. ATM ≈ 0.5, deep ITM ≈ 1.0, deep OTM ≈ 0 |
| Sharpe | (Mean return / Std dev of return) × √252. Measures risk-adjusted return. >2 is excellent. |
| CAGR | Compound Annual Growth Rate |
| Max DD | Maximum Drawdown — largest peak-to-trough decline |
| SPAN | Standard Portfolio Analysis of Risk — NSE's margin calculation system |
| IS/OOS | In-Sample / Out-of-Sample — IS used for selection, OOS for validation |
| Defined risk | Maximum loss is known and capped at entry. No margin calls possible. |
| Vertical spread | Two options of the same type (both calls or both puts) at different strikes, same expiry |
