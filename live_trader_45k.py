"""
LIVE TRADER — ₹45K Margin Portfolio (v9 optimized)
====================================================
3 defined-risk NIFTY option spreads, weekly expiry, daily entry.

Strategies (EW allocation, 1 lot each, ₹15K margin each = ₹45K total):
  1. Bull Put Spread A  : Sell ATM PE  + Buy ATM+300 PE    (weekly)
  2. Bull Call Spread    : Sell ATM CE  + Buy ATM+300 CE    (weekly)
  3. Bear Put Spread     : Sell ATM-100 PE + Buy ATM+200 PE (weekly)

All spreads are defined-risk vertical spreads (same expiry, same type).
Max loss per spread = strike width × 75.

Backtest (OOS Jan 2023 – Jul 2025, ₹1/leg slippage, all costs):
  Full: CAGR=7.3%  Sharpe=1.83  MaxDD=-4.53%
  OOS:  CAGR=11.5% Sharpe=2.66  MaxDD=-0.99%
  Every year profitable incl. 2020 (+5.7%) and 2022 (+4.9%)
  OOS: 31 months, only 1 losing month (-₹68)

Capital: ₹1,00,000 (45% deployed = ₹45K margin, ₹55K cash buffer)

Cycle: enter at 9:20 AM, hold overnight, exit + re-enter next 9:20 AM.

Usage:
    python live_trader_45k.py auto           # autonomous paper trading
    python live_trader_45k.py auto --live    # autonomous real trading
    python live_trader_45k.py book           # show today's target book
    python live_trader_45k.py enter          # manual paper entry
    python live_trader_45k.py enter --live   # manual live entry
    python live_trader_45k.py exit --live    # manual close all
    python live_trader_45k.py pnl            # check paper P&L
    python live_trader_45k.py positions      # show broker positions

Setup:
    pip install dhanhq requests schedule python-dotenv
    Create .env with DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN
"""

import os, sys, json, argparse, datetime, logging, time as _time, traceback
from pathlib import Path

try:
    from dhanhq import dhanhq, DhanContext
    HAS_DHANHQ = True
except ImportError:
    HAS_DHANHQ = False

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass

# ─── Config ───────────────────────────────────────────────────────────────

DHAN_CLIENT_ID    = os.environ.get("DHAN_CLIENT_ID", "")
DHAN_ACCESS_TOKEN = os.environ.get("DHAN_ACCESS_TOKEN", "")

NIFTY_SCRIP    = 13
LOT_SIZE       = 75
CAPITAL        = 100_000

STATE_FILE = Path(__file__).parent / "trader_state_45k.json"
LOG_FILE   = Path(__file__).parent / "trader_45k.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()],
)
log = logging.getLogger("live_trader_45k")

NSE_HOLIDAYS_2026 = {
    datetime.date(2026, 1, 26), datetime.date(2026, 3, 10),
    datetime.date(2026, 3, 30), datetime.date(2026, 4, 3),
    datetime.date(2026, 4, 14), datetime.date(2026, 5, 1),
    datetime.date(2026, 8, 15), datetime.date(2026, 8, 19),
    datetime.date(2026, 10, 2), datetime.date(2026, 10, 20),
    datetime.date(2026, 10, 21), datetime.date(2026, 11, 5),
    datetime.date(2026, 11, 9), datetime.date(2026, 12, 25),
}

# ─── Strategy Definitions ────────────────────────────────────────────────
#
# All weekly expiry, all defined-risk, 1 lot per leg, same-expiry vertical spreads.
#
# Offset convention (matches csv2.csv naming):
#   CE: strike = ATM + offset   (offset -200 → ITM call, offset +100 → OTM call)
#   PE: strike = ATM - offset   (offset -200 → OTM put at ATM+200, offset 0 → ATM put)
#
# Strategy 1: Bull Put Spread A
#   Sell 1 ATM Put + Buy 1 ATM+300 Put (weekly)
#   csv2 name: "Short One ATM Put; Long One ATM+300 Put Current Week Expiry"
#   Max loss: 300 × 75 = ₹22,500. Margin: ~₹15,000 SPAN.
#   Profits when NIFTY stays above ATM.
#
# Strategy 2: Bull Call Spread
#   Sell 1 ATM Call + Buy 1 ATM+300 Call (weekly)
#   csv2 name: "Short One ATM Call; Long One ATM+300 Call Current Week Expiry"
#   Max loss: 300 × 75 = ₹22,500. Margin: ~₹15,000 SPAN.
#   Profits from theta: short ATM call decays faster than long OTM call.
#
# Strategy 3: Bear Put Spread
#   Sell 1 ATM-100 Put + Buy 1 ATM+200 Put (weekly)
#   csv2 name: "Short One ATM-100 Put; Long One ATM+200 Put Current Week Expiry"
#   Max loss: 300 × 75 = ₹22,500 (width = |-100 - 200| = 300 on put side).
#   Margin: ~₹15,000 SPAN.
#   Profits when NIFTY stays near or above ATM-100.

STRATEGIES = [
    {
        "name": "Bull_Put_A",
        "legs": [
            {"side": "SELL", "type": "PE", "offset": 0,     "lots": 1},
            {"side": "BUY",  "type": "PE", "offset": -300,  "lots": 1},
        ],
    },
    {
        "name": "Bull_Call",
        "legs": [
            {"side": "SELL", "type": "CE", "offset": 0,     "lots": 1},
            {"side": "BUY",  "type": "CE", "offset": 300,   "lots": 1},
        ],
    },
    {
        "name": "Bear_Put",
        "legs": [
            {"side": "SELL", "type": "PE", "offset": 100,   "lots": 1},
            {"side": "BUY",  "type": "PE", "offset": -200,  "lots": 1},
        ],
    },
]

MAX_RETRY = 3
API_DELAY = 3  # seconds between API calls


# ─── Dhan API ─────────────────────────────────────────────────────────────

def _headers():
    return {
        "access-token": DHAN_ACCESS_TOKEN,
        "client-id": DHAN_CLIENT_ID,
        "Content-Type": "application/json",
    }


def _api_post(url, payload, retries=MAX_RETRY):
    import requests
    for attempt in range(retries):
        try:
            resp = requests.post(url, headers=_headers(), json=payload, timeout=30)
            if resp.status_code == 429:
                wait = 5 * (attempt + 1)
                log.warning(f"Rate limited, waiting {wait}s (attempt {attempt+1}/{retries})")
                _time.sleep(wait)
                continue
            if resp.status_code != 200:
                log.warning(f"API {resp.status_code}: {resp.text[:200]}")
                if attempt < retries - 1:
                    _time.sleep(2)
                    continue
                return None
            return resp.json()
        except requests.exceptions.Timeout:
            log.warning(f"API timeout (attempt {attempt+1}/{retries})")
            _time.sleep(2)
        except requests.exceptions.ConnectionError:
            log.warning(f"API connection error (attempt {attempt+1}/{retries})")
            _time.sleep(5)
        except Exception as e:
            log.error(f"API error: {e}")
            if attempt < retries - 1:
                _time.sleep(2)
    return None


def get_dhan():
    if not HAS_DHANHQ:
        log.error("Install dhanhq: pip install dhanhq")
        sys.exit(1)
    if not DHAN_CLIENT_ID or not DHAN_ACCESS_TOKEN:
        log.error("Set DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN in .env")
        sys.exit(1)
    return dhanhq(DhanContext(DHAN_CLIENT_ID, DHAN_ACCESS_TOKEN))


def get_expiry_list():
    data = _api_post("https://api.dhan.co/v2/optionchain/expirylist",
                     {"UnderlyingScrip": NIFTY_SCRIP, "UnderlyingSeg": "IDX_I"})
    if not data or "data" not in data or not data["data"]:
        log.error(f"Expiry list failed: {data}")
        return None
    return sorted(data["data"])


def get_option_chain(expiry_str):
    """Fetch option chain, return (spot, {(strike,type): sec_id}) or (None, None)."""
    data = _api_post("https://api.dhan.co/v2/optionchain",
                     {"UnderlyingScrip": NIFTY_SCRIP, "UnderlyingSeg": "IDX_I",
                      "Expiry": expiry_str})
    if not data or "data" not in data:
        log.error(f"Option chain failed: {data}")
        return None, None
    spot = data["data"].get("last_price", 0)
    sec_map = {}
    for strike_key, sdata in data["data"].get("oc", {}).items():
        strike = int(float(strike_key))
        for ot in ["ce", "pe"]:
            if ot in sdata and sdata[ot].get("security_id"):
                sec_map[(strike, ot.upper())] = str(sdata[ot]["security_id"])
    return spot, sec_map


def fetch_ltp_batch(sec_ids):
    if not sec_ids:
        return {}
    data = _api_post("https://api.dhan.co/v2/marketfeed/ltp",
                     {"NSE_FNO": [int(s) for s in sec_ids]})
    result = {}
    if data and "data" in data and "NSE_FNO" in data["data"]:
        for sid, info in data["data"]["NSE_FNO"].items():
            result[str(sid)] = info.get("last_price", 0)
    return result


def round_strike(price, step=50):
    return int(round(price / step) * step)


# ─── Order Book ───────────────────────────────────────────────────────────

def build_book():
    """Fetch market data and build the target order book. Returns (orders, spot, atm) or raises."""
    expiries = get_expiry_list()
    if not expiries:
        raise RuntimeError("Failed to fetch expiry list")
    weekly_exp = expiries[0]
    log.info(f"Weekly expiry: {weekly_exp}")

    _time.sleep(API_DELAY)
    spot, sec_map = get_option_chain(weekly_exp)
    if spot is None:
        raise RuntimeError("Failed to fetch option chain")
    if spot <= 0:
        raise RuntimeError(f"Invalid spot price: {spot}")

    atm = round_strike(spot)
    log.info(f"NIFTY spot={spot:.1f}  ATM={atm}  contracts={len(sec_map)}")

    orders = []
    missing = []
    for strat in STRATEGIES:
        for leg in strat["legs"]:
            if leg["type"] == "PE":
                strike = atm - leg["offset"]
            else:
                strike = atm + leg["offset"]

            sec_id = sec_map.get((strike, leg["type"]))
            if not sec_id:
                missing.append(f"NIFTY {strike}{leg['type']} exp={weekly_exp}")
                log.warning(f"No contract for NIFTY {strike}{leg['type']} exp={weekly_exp}")

            orders.append({
                "strategy":    strat["name"],
                "side":        leg["side"],
                "opt_type":    leg["type"],
                "strike":      strike,
                "expiry":      weekly_exp,
                "lots":        leg["lots"],
                "quantity":    leg["lots"] * LOT_SIZE,
                "security_id": sec_id,
            })

    if missing:
        log.warning(f"Missing contracts: {missing}")

    return orders, spot, atm


def print_book(orders):
    print(f"\n  {'Strategy':<16} {'Side':<5} {'Type':<3} {'Strike':>7} "
          f"{'Expiry':<12} {'Lots':>4} {'Qty':>4} {'SecID':<10}")
    print("  " + "─" * 68)
    for o in orders:
        print(f"  {o['strategy']:<16} {o['side']:<5} {o['opt_type']:<3} {o['strike']:>7} "
              f"{o['expiry']:<12} {o['lots']:>4} {o['quantity']:>4} {o.get('security_id') or 'N/A':<10}")

    print(f"\n  Net position:")
    net = {}
    for o in orders:
        key = (o["opt_type"], o["strike"], o["expiry"])
        sign = 1 if o["side"] == "BUY" else -1
        net[key] = net.get(key, 0) + sign * o["quantity"]
    for key in sorted(net):
        qty = net[key]
        d = "LONG" if qty > 0 else "SHORT"
        print(f"    {key[0]} {key[1]:>6} exp={key[2]}  {d} {abs(qty)} ({abs(qty)//LOT_SIZE}L)")


def validate_orders(orders):
    """Sanity checks before execution."""
    valid = [o for o in orders if o.get("security_id")]
    if not valid:
        return False, "No valid orders (all security_ids missing)"

    total_qty = sum(o["quantity"] for o in valid)
    if total_qty > LOT_SIZE * 10:
        return False, f"Suspicious total qty: {total_qty} (expected ~{LOT_SIZE * len(STRATEGIES) * 2})"

    strikes = [o["strike"] for o in valid]
    if max(strikes) - min(strikes) > 1000:
        return False, f"Strike range too wide: {min(strikes)}-{max(strikes)}"

    for o in valid:
        if o["quantity"] != LOT_SIZE:
            return False, f"Unexpected quantity {o['quantity']} for {o['strategy']}"

    return True, "OK"


# ─── Execute ──────────────────────────────────────────────────────────────

def execute_orders(dhan, orders, live=False):
    valid = [o for o in orders if o.get("security_id")]
    if not valid:
        log.error("No valid orders to execute")
        return []

    ok, msg = validate_orders(valid)
    if not ok:
        log.error(f"Order validation failed: {msg}")
        return []

    ltp_map = {}
    if not live:
        sids = list(set(o["security_id"] for o in valid))
        ltp_map = fetch_ltp_batch(sids)

    results = []
    for o in valid:
        tx = o["side"]
        if live:
            log.info(f"LIVE: {o['strategy']} {tx} {o['quantity']}x "
                     f"NIFTY {o['strike']}{o['opt_type']} exp={o['expiry']}")
            for attempt in range(MAX_RETRY):
                try:
                    resp = dhan.place_order(
                        security_id=o["security_id"],
                        exchange_segment=dhan.NSE_FNO,
                        transaction_type=dhan.BUY if tx == "BUY" else dhan.SELL,
                        quantity=o["quantity"],
                        order_type=dhan.MARKET,
                        product_type=dhan.MARGIN,
                        validity=dhan.DAY,
                        price=0,
                    )
                    log.info(f"  -> {resp}")
                    results.append({"order": o, "response": resp})
                    break
                except Exception as e:
                    log.error(f"  -> FAILED (attempt {attempt+1}): {e}")
                    if attempt < MAX_RETRY - 1:
                        _time.sleep(2)
                    else:
                        results.append({"order": o, "error": str(e)})
            _time.sleep(0.5)
        else:
            ltp = ltp_map.get(str(o["security_id"]), 0)
            o["entry_price"] = ltp
            log.info(f"PAPER: {o['strategy']} {tx} {o['quantity']}x "
                     f"NIFTY {o['strike']}{o['opt_type']} LTP={ltp:.2f}")
            results.append({"order": o, "paper": True})

    return results


def close_all_positions(dhan, live=False):
    try:
        resp = dhan.get_positions()
    except Exception as e:
        log.error(f"Failed to fetch positions: {e}")
        return

    if not resp or "data" not in resp or not resp["data"]:
        log.info("No open positions")
        return

    for pos in resp["data"]:
        if pos.get("exchangeSegment") != "NSE_FNO":
            continue
        net = pos.get("netQty", 0)
        if net == 0:
            continue

        side_str = "SELL" if net > 0 else "BUY"
        qty = abs(net)
        sec_id = str(pos["securityId"])
        symbol = pos.get("tradingSymbol", "?")

        if live:
            log.info(f"CLOSING: {side_str} {qty}x {symbol}")
            for attempt in range(MAX_RETRY):
                try:
                    r = dhan.place_order(
                        security_id=sec_id,
                        exchange_segment=dhan.NSE_FNO,
                        transaction_type=dhan.SELL if net > 0 else dhan.BUY,
                        quantity=qty,
                        order_type=dhan.MARKET,
                        product_type=dhan.MARGIN,
                        validity=dhan.DAY,
                        price=0,
                    )
                    log.info(f"  -> {r}")
                    break
                except Exception as e:
                    log.error(f"  -> FAILED (attempt {attempt+1}): {e}")
                    if attempt < MAX_RETRY - 1:
                        _time.sleep(2)
            _time.sleep(0.5)
        else:
            log.info(f"PAPER CLOSE: {side_str} {qty}x {symbol}")


# ─── P&L ──────────────────────────────────────────────────────────────────

def show_pnl():
    state = load_state()
    if not state or state.get("action") != "enter" or not state.get("orders"):
        print("No open positions. Run 'enter' first.")
        return

    orders = state["orders"]
    valid = [o for o in orders if o.get("security_id") and o.get("entry_price", 0) > 0]
    if not valid:
        print("No positions with entry prices (enter during market hours).")
        return

    ltp_map = fetch_ltp_batch(list(set(o["security_id"] for o in valid)))

    print(f"\n  Open since: {state['timestamp']}")
    print(f"  {'Strategy':<16} {'Side':<5} {'Strike':>6} {'Entry':>8} {'Now':>8} {'Qty':>4} {'P&L':>10}")
    print("  " + "─" * 62)

    total_pnl = 0
    strat_pnl = {}

    for o in valid:
        entry = o["entry_price"]
        now = ltp_map.get(str(o["security_id"]), 0)
        sign = 1 if o["side"] == "BUY" else -1
        pnl = (now - entry) * sign * o["quantity"]
        total_pnl += pnl
        strat_pnl[o["strategy"]] = strat_pnl.get(o["strategy"], 0) + pnl
        print(f"  {o['strategy']:<16} {o['side']:<5} {o['strike']:>6} "
              f"{entry:>8.2f} {now:>8.2f} {o['quantity']:>4} {pnl:>+10,.0f}")

    print("  " + "─" * 62)
    print(f"  {'TOTAL':<44} {total_pnl:>+10,.0f}")
    print(f"\n  Per strategy:")
    for s, p in sorted(strat_pnl.items()):
        print(f"    {s:<16} {p:>+,.0f}")
    print(f"\n  Capital: {CAPITAL:,}  Return: {total_pnl/CAPITAL*100:>+.2f}%")


def show_positions(dhan):
    try:
        resp = dhan.get_positions()
    except Exception as e:
        print(f"Failed to fetch positions: {e}")
        return

    if not resp or "data" not in resp or not resp["data"]:
        print("No open positions")
        return
    print(f"\n  {'Symbol':<30} {'NetQty':>7} {'Unrealized':>12} {'Realized':>12}")
    print("  " + "─" * 65)
    for pos in resp["data"]:
        if pos.get("exchangeSegment") != "NSE_FNO":
            continue
        if pos.get("netQty", 0) == 0:
            continue
        print(f"  {pos.get('tradingSymbol', '?'):<30} "
              f"{pos.get('netQty', 0):>7} "
              f"{pos.get('unrealizedProfit', 0):>12.2f} "
              f"{pos.get('realizedProfit', 0):>12.2f}")


# ─── State ────────────────────────────────────────────────────────────────

def save_state(orders, action):
    state = {
        "timestamp": datetime.datetime.now().isoformat(),
        "action": action,
        "orders": orders,
    }
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, default=str))
    tmp.replace(STATE_FILE)


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except (json.JSONDecodeError, OSError) as e:
            log.warning(f"Corrupt state file, ignoring: {e}")
            return None
    return None


# ─── Autonomous Loop ──────────────────────────────────────────────────────

def is_trading_day(date=None):
    d = date or datetime.date.today()
    return d.weekday() < 5 and d not in NSE_HOLIDAYS_2026


def run_auto(live=False):
    try:
        import schedule
    except ImportError:
        print("pip install schedule")
        sys.exit(1)

    mode = "LIVE" if live else "PAPER"
    log.info(f"AUTONOMOUS MODE ({mode}) — trades daily at 9:20 AM")
    log.info(f"Capital: {CAPITAL:,}  Strategies: {len(STRATEGIES)}  "
             f"Legs: {sum(len(s['legs']) for s in STRATEGIES)}")
    log.info(f"Run in tmux: tmux new -s trader45k "
             f"'python live_trader_45k.py auto{' --live' if live else ''}'")

    def morning_job():
        if not is_trading_day():
            log.info(f"Not a trading day ({datetime.date.today()}), skipping")
            return

        log.info(f"=== {datetime.date.today()} === MORNING JOB ({mode}) ===")

        try:
            dhan = get_dhan()

            state = load_state()
            if state and state.get("action") == "enter":
                log.info("Step 1: Closing yesterday's positions...")
                close_all_positions(dhan, live=live)
                save_state([], "exit")
                _time.sleep(5)
            else:
                log.info("Step 1: No positions to close")

            log.info("Step 2: Building order book...")
            orders, spot, atm = build_book()
            print_book(orders)

            log.info("Step 3: Executing orders...")
            results = execute_orders(dhan, orders, live=live)

            executed = [r.get("order", {}) for r in results if "error" not in r]
            if executed:
                save_state(executed, "enter")
                log.info(f"Done: {len(executed)}/{len(results)} orders placed ({mode})")
            else:
                log.error("All orders failed, not saving state")

        except Exception as e:
            log.error(f"Morning job failed: {e}")
            log.error(traceback.format_exc())

    schedule.every().day.at("09:20").do(morning_job)

    now = datetime.datetime.now()
    if (is_trading_day() and 9 <= now.hour < 15
            and (not load_state() or load_state().get("action") != "enter")):
        log.info("Started during market hours with no positions — running now")
        morning_job()

    while True:
        schedule.run_pending()
        _time.sleep(30)


# ─── CLI ──────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(
        description="45K Margin NIFTY Spread Trader — 3 defined-risk strategies, daily")
    ap.add_argument("action",
                    choices=["auto", "enter", "exit", "book", "pnl", "positions"],
                    help="auto=autonomous, enter/exit=manual, "
                         "book=show orders, pnl=paper P&L, positions=broker positions")
    ap.add_argument("--live", action="store_true",
                    help="Place real orders (default: paper mode)")
    args = ap.parse_args()

    if args.action == "auto":
        run_auto(live=args.live)
        return

    if args.action == "pnl":
        show_pnl()
        return

    dhan = get_dhan()

    if args.action == "positions":
        show_positions(dhan)
        return

    if args.action == "exit":
        close_all_positions(dhan, live=args.live)
        save_state([], "exit")
        return

    if args.action == "book":
        orders, spot, atm = build_book()
        print_book(orders)
        return

    if args.action == "enter":
        if args.live:
            print(f"\n  LIVE MODE — real orders on {CAPITAL:,} capital")
            print(f"  Strategies: {', '.join(s['name'] for s in STRATEGIES)}")
            print(f"  Total legs: {sum(len(s['legs']) for s in STRATEGIES)}")
            if input("  Type YES to confirm: ") != "YES":
                print("  Aborted.")
                return
        orders, spot, atm = build_book()
        print_book(orders)
        results = execute_orders(dhan, orders, live=args.live)
        executed = [r.get("order", {}) for r in results if "error" not in r]
        if executed:
            save_state(executed, "enter")
        print(f"\n  {'LIVE' if args.live else 'PAPER'}: {len(executed)} orders placed")


if __name__ == "__main__":
    main()
