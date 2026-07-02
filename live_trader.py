"""
LIVE TRADER — ₹1L Capital-Constrained Portfolio
================================================
3 defined-risk NIFTY option spreads, daily entry, autonomous execution.
No stop-loss (intraday noise exceeds any practical threshold).

Strategies (1 lot each):
  1. Bull Call Spread A  : Buy 1 ATM-200 CE + Sell 1 ATM CE    (weekly)
  2. Bull Call Spread B  : Buy 1 ATM-300 CE + Sell 1 ATM CE    (weekly)
  3. Bear Call Spread    : Sell 1 ATM+100 CE + Buy 1 ATM+300 CE (weekly)

Cycle: enter at 9:25 AM, hold overnight, exit + re-enter next 9:25 AM.
Expiry: always uses next week's expiry (never same-day).

Usage:
    python live_trader.py cycle          # ← run this each morning after 9:20
    python live_trader.py cycle --live   # same, real orders
    python live_trader.py pnl            # check during the day
    python live_trader.py report         # analyze trade log after N days

    python live_trader.py auto           # daemon mode (needs always-on machine)
    python live_trader.py enter          # manual paper entry
    python live_trader.py enter --live   # manual live entry
    python live_trader.py exit --live    # manual close all
    python live_trader.py pnl            # check paper P&L
    python live_trader.py positions      # show broker positions
    python live_trader.py book           # show today's target book
    python live_trader.py report         # analyze trade log

Setup:
    pip install dhanhq requests schedule python-dotenv
    Create .env with DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN
"""

import os, sys, json, argparse, datetime, logging, time as _time, csv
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
ENV_FILE       = Path(__file__).parent / ".env"

STATE_FILE = Path(__file__).parent / "trader_state.json"
LOG_FILE   = Path(__file__).parent / "trader.log"
TRADE_LOG  = Path(__file__).parent / "trade_log.csv"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()],
)
log = logging.getLogger("live_trader")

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

STRATEGIES = [
    {
        "name": "Bull_Call_A",
        "legs": [
            {"side": "BUY",  "type": "CE", "offset": -200, "lots": 1, "expiry": "weekly"},
            {"side": "SELL", "type": "CE", "offset": 0,     "lots": 1, "expiry": "weekly"},
        ],
    },
    {
        "name": "Bull_Call_B",
        "legs": [
            {"side": "BUY",  "type": "CE", "offset": -300, "lots": 1, "expiry": "weekly"},
            {"side": "SELL", "type": "CE", "offset": 0,     "lots": 1, "expiry": "weekly"},
        ],
    },
    {
        "name": "Bear_Call",
        "legs": [
            {"side": "SELL", "type": "CE", "offset": 100,  "lots": 1, "expiry": "weekly"},
            {"side": "BUY",  "type": "CE", "offset": 300,  "lots": 1, "expiry": "weekly"},
        ],
    },
]

# ─── Dhan API ─────────────────────────────────────────────────────────────

def _headers():
    return {
        "access-token": DHAN_ACCESS_TOKEN,
        "client-id": DHAN_CLIENT_ID,
        "Content-Type": "application/json",
    }


def renew_token():
    """Renew the Dhan access token (valid 24h) and update .env + globals."""
    global DHAN_ACCESS_TOKEN
    import requests
    log.info("Renewing Dhan access token...")
    resp = requests.get(
        "https://api.dhan.co/v2/RenewToken",
        headers={"access-token": DHAN_ACCESS_TOKEN, "dhanClientId": DHAN_CLIENT_ID},
        timeout=30,
    )
    if resp.status_code != 200:
        log.error(f"Token renewal failed: {resp.status_code} {resp.text[:200]}")
        return False
    data = resp.json()
    new_token = data.get("token") or data.get("data", {}).get("access_token") or data.get("access_token")
    if not new_token:
        log.error(f"Token renewal returned no token: {data}")
        return False

    # Write to .env FIRST — renewal invalidates the old token immediately,
    # so if we crash after the API call but before saving, the old token is dead.
    # Atomic write via temp file to avoid partial writes.
    if ENV_FILE.exists():
        lines = ENV_FILE.read_text().splitlines()
        new_lines = []
        for line in lines:
            if line.startswith("DHAN_ACCESS_TOKEN="):
                new_lines.append(f"DHAN_ACCESS_TOKEN={new_token}")
            else:
                new_lines.append(line)
        tmp = ENV_FILE.with_suffix(".env.tmp")
        tmp.write_text("\n".join(new_lines) + "\n")
        tmp.replace(ENV_FILE)

    DHAN_ACCESS_TOKEN = new_token
    os.environ["DHAN_ACCESS_TOKEN"] = new_token

    log.info(f"Token renewed (expires {data.get('expiryTime', '?')})")
    return True


def _api_post(url, payload):
    import requests
    resp = requests.post(url, headers=_headers(), json=payload, timeout=30)
    data = resp.json()
    if resp.status_code == 401 or (data.get("status") == "failed" and "Authentication" in str(data.get("data", ""))):
        log.warning("Auth failed, attempting token renewal...")
        if renew_token():
            resp = requests.post(url, headers=_headers(), json=payload, timeout=30)
            data = resp.json()
            if resp.status_code == 401:
                log.error("Auth still failing after renewal — token may be fully expired")
                sys.exit(1)
            return data
        log.error("AUTH FAILED — generate a new token at https://dhanhq.co")
        sys.exit(1)
    return data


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
    if "data" not in data or not data["data"]:
        log.error(f"Expiry list failed: {data}")
        sys.exit(1)
    return sorted(data["data"])


def get_option_chain(expiry_str):
    data = _api_post("https://api.dhan.co/v2/optionchain",
                     {"UnderlyingScrip": NIFTY_SCRIP, "UnderlyingSeg": "IDX_I",
                      "Expiry": expiry_str})
    spot = 0
    sec_map = {}
    if "data" in data:
        spot = data["data"].get("last_price", 0)
        for strike_key, sdata in data["data"].get("oc", {}).items():
            strike = int(float(strike_key))
            for ot in ["ce", "pe"]:
                if ot in sdata and sdata[ot].get("security_id"):
                    sec_map[(strike, ot.upper())] = str(sdata[ot]["security_id"])
    return spot, sec_map


def fetch_ltp_batch(sec_ids, retries=0):
    """Get LTPs for multiple security_ids. With retries>0, retries if all prices are 0."""
    if not sec_ids:
        return {}
    for attempt in range(1 + retries):
        data = _api_post("https://api.dhan.co/v2/marketfeed/ltp",
                         {"NSE_FNO": [int(s) for s in sec_ids]})
        result = {}
        if "data" in data and "NSE_FNO" in data["data"]:
            for sid, info in data["data"]["NSE_FNO"].items():
                result[sid] = info.get("last_price", 0)
        if retries > 0 and all(v == 0 for v in result.values()) and attempt < retries:
            log.warning(f"All LTPs are ₹0, retrying in {10*(attempt+1)}s ({attempt+1}/{retries})...")
            _time.sleep(10 * (attempt + 1))
            continue
        return result
    return result


def round_strike(price, step=50):
    return int(round(price / step) * step)


# ─── Order Book ───────────────────────────────────────────────────────────

def build_book():
    expiries = get_expiry_list()
    today = datetime.date.today().isoformat()
    weekly_exp = expiries[0]
    if weekly_exp <= today and len(expiries) > 1:
        weekly_exp = expiries[1]
        log.info(f"Skipping same-day/past expiry ({expiries[0]}), using next: {weekly_exp}")
    log.info(f"Weekly expiry: {weekly_exp}")

    _time.sleep(3)
    spot, sec_map = get_option_chain(weekly_exp)
    atm = round_strike(spot)
    log.info(f"NIFTY spot={spot:.1f}  ATM={atm}  contracts={len(sec_map)}")

    orders = []
    for strat in STRATEGIES:
        for leg in strat["legs"]:
            if leg["type"] == "PE":
                strike = atm - leg["offset"]
            else:
                strike = atm + leg["offset"]

            sec_id = sec_map.get((strike, leg["type"]))
            if not sec_id:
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


# ─── Execute ──────────────────────────────────────────────────────────────

def execute_orders(dhan, orders, live=False):
    valid = [o for o in orders if o.get("security_id")]
    if not valid:
        log.error("No valid orders to execute")
        return []

    ltp_map = {}
    if not live:
        sids = list(set(o["security_id"] for o in valid))
        ltp_map = fetch_ltp_batch(sids, retries=5)

    results = []
    for o in valid:
        tx = o["side"]
        if live:
            log.info(f"LIVE: {o['strategy']} {tx} {o['quantity']}x "
                     f"NIFTY {o['strike']}{o['opt_type']} exp={o['expiry']}")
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
            except Exception as e:
                log.error(f"  -> FAILED: {e}")
                results.append({"order": o, "error": str(e)})
        else:
            ltp = ltp_map.get(str(o["security_id"]), 0)
            o["entry_price"] = ltp
            log.info(f"PAPER: {o['strategy']} {tx} {o['quantity']}x "
                     f"NIFTY {o['strike']}{o['opt_type']} LTP=₹{ltp:.2f}")
            results.append({"order": o, "paper": True})

    return results


def close_all_positions(dhan, live=False):
    resp = dhan.get_positions()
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
            except Exception as e:
                log.error(f"  -> FAILED: {e}")
        else:
            log.info(f"PAPER CLOSE: {side_str} {qty}x {symbol}")


# ─── Trade Log ───────────────────────────────────────────────────────────

TRADE_LOG_FIELDS = [
    "date", "entry_time", "exit_time", "nifty_spot", "nifty_return_pct",
    "atm", "expiry",
    "bull_a_pnl", "bull_b_pnl", "bear_pnl", "total_pnl", "return_pct",
    "mae", "mfe",
    "bull_a_entry", "bull_a_exit", "bull_a_slippage",
    "bull_b_entry", "bull_b_exit", "bull_b_slippage",
    "bear_entry", "bear_exit", "bear_slippage",
    "margin_used",
]


def _ensure_trade_log():
    if not TRADE_LOG.exists():
        with open(TRADE_LOG, "w", newline="") as f:
            csv.DictWriter(f, fieldnames=TRADE_LOG_FIELDS).writeheader()


def log_trade(row):
    _ensure_trade_log()
    with open(TRADE_LOG, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=TRADE_LOG_FIELDS)
        w.writerow({k: row.get(k, "") for k in TRADE_LOG_FIELDS})
    log.info(f"TRADE LOG: {row.get('date')} total=₹{row.get('total_pnl', 0):+,.0f} "
             f"A=₹{row.get('bull_a_pnl', 0):+,.0f} B=₹{row.get('bull_b_pnl', 0):+,.0f} "
             f"Bear=₹{row.get('bear_pnl', 0):+,.0f} MAE=₹{row.get('mae', 0):+,.0f} MFE=₹{row.get('mfe', 0):+,.0f}")


def record_exit(state, exit_ltp_map):
    """Build a trade log row from yesterday's entry state and today's exit prices."""
    orders = state.get("orders", [])
    valid = [o for o in orders if o.get("security_id") and o.get("entry_price", 0) > 0]
    if not valid:
        return None

    now = datetime.datetime.now()
    strat_pnl = {}
    strat_entry = {}
    strat_exit = {}
    total_pnl = 0

    for o in valid:
        entry = o["entry_price"]
        exit_price = exit_ltp_map.get(str(o["security_id"]), 0)
        sign = 1 if o["side"] == "BUY" else -1
        pnl = (exit_price - entry) * sign * o["quantity"]
        total_pnl += pnl

        sname = o["strategy"]
        strat_pnl[sname] = strat_pnl.get(sname, 0) + pnl

        if sname not in strat_entry:
            strat_entry[sname] = []
            strat_exit[sname] = []
        strat_entry[sname].append(entry)
        strat_exit[sname].append(exit_price)

    entry_ts = state.get("timestamp", "")
    entry_date = entry_ts[:10] if entry_ts else str(datetime.date.today())
    spot = state.get("spot", 0)
    excursion = state.get("excursion", {})

    def _fmt_prices(prices):
        return "/".join(f"{p:.2f}" for p in prices)

    row = {
        "date": entry_date,
        "entry_time": entry_ts[11:19] if len(entry_ts) > 11 else "",
        "exit_time": now.strftime("%H:%M:%S"),
        "nifty_spot": spot,
        "nifty_return_pct": "",
        "atm": state.get("atm", ""),
        "expiry": state.get("expiry", ""),
        "bull_a_pnl": round(strat_pnl.get("Bull_Call_A", 0)),
        "bull_b_pnl": round(strat_pnl.get("Bull_Call_B", 0)),
        "bear_pnl": round(strat_pnl.get("Bear_Call", 0)),
        "total_pnl": round(total_pnl),
        "return_pct": round(total_pnl / CAPITAL * 100, 2),
        "mae": round(excursion.get("mae", 0)),
        "mfe": round(excursion.get("mfe", 0)),
        "bull_a_entry": _fmt_prices(strat_entry.get("Bull_Call_A", [])),
        "bull_a_exit": _fmt_prices(strat_exit.get("Bull_Call_A", [])),
        "bull_a_slippage": "",
        "bull_b_entry": _fmt_prices(strat_entry.get("Bull_Call_B", [])),
        "bull_b_exit": _fmt_prices(strat_exit.get("Bull_Call_B", [])),
        "bull_b_slippage": "",
        "bear_entry": _fmt_prices(strat_entry.get("Bear_Call", [])),
        "bear_exit": _fmt_prices(strat_exit.get("Bear_Call", [])),
        "bear_slippage": "",
        "margin_used": "",
    }
    return row


# ─── Intraday Excursion Tracker ──────────────────────────────────────────

def track_excursion():
    """Sample current P&L and update MAE/MFE in state. Called every 2 min."""
    state = load_state()
    if not state or state.get("action") != "enter" or not state.get("orders"):
        return

    orders = state["orders"]
    valid = [o for o in orders if o.get("security_id") and o.get("entry_price", 0) > 0]
    if not valid:
        return

    try:
        ltp_map = fetch_ltp_batch(list(set(o["security_id"] for o in valid)))
    except Exception as e:
        log.error(f"Excursion fetch failed: {e}")
        return

    total_pnl = 0
    strat_pnl = {}
    for o in valid:
        entry = o["entry_price"]
        now_price = ltp_map.get(str(o["security_id"]), entry)
        sign = 1 if o["side"] == "BUY" else -1
        pnl = (now_price - entry) * sign * o["quantity"]
        total_pnl += pnl
        strat_pnl[o["strategy"]] = strat_pnl.get(o["strategy"], 0) + pnl

    exc = state.get("excursion", {"mae": 0, "mfe": 0, "samples": []})
    exc["mae"] = min(exc.get("mae", 0), total_pnl)
    exc["mfe"] = max(exc.get("mfe", 0), total_pnl)

    sample = {
        "time": datetime.datetime.now().strftime("%H:%M"),
        "total": round(total_pnl),
    }
    for s, p in strat_pnl.items():
        sample[s] = round(p)
    exc.setdefault("samples", []).append(sample)

    state["excursion"] = exc
    STATE_FILE.write_text(json.dumps(state, indent=2, default=str))

    log.info(f"EXCURSION: P&L=₹{total_pnl:+,.0f} MAE=₹{exc['mae']:+,.0f} MFE=₹{exc['mfe']:+,.0f} "
             f"| A=₹{strat_pnl.get('Bull_Call_A', 0):+,.0f} "
             f"B=₹{strat_pnl.get('Bull_Call_B', 0):+,.0f} "
             f"Bear=₹{strat_pnl.get('Bear_Call', 0):+,.0f}")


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
              f"₹{entry:>7.2f} ₹{now:>7.2f} {o['quantity']:>4} ₹{pnl:>+9,.0f}")

    print("  " + "─" * 62)
    print(f"  {'TOTAL':<44} ₹{total_pnl:>+9,.0f}")
    print(f"\n  Per strategy:")
    for s, p in strat_pnl.items():
        print(f"    {s:<16} ₹{p:>+,.0f}")
    print(f"\n  Capital: ₹{CAPITAL:,}  Return: {total_pnl/CAPITAL*100:>+.2f}%")

    exc = state.get("excursion", {})
    if exc:
        print(f"\n  Intraday excursion:")
        print(f"    MAE (worst):  ₹{exc.get('mae', 0):+,.0f}")
        print(f"    MFE (best):   ₹{exc.get('mfe', 0):+,.0f}")
        print(f"    Samples:      {len(exc.get('samples', []))}")


def show_positions(dhan):
    resp = dhan.get_positions()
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


# ─── Report ──────────────────────────────────────────────────────────────

def show_report():
    if not TRADE_LOG.exists():
        print("No trade log yet. Run 'auto' to start collecting data.")
        return

    import csv as _csv
    with open(TRADE_LOG) as f:
        rows = list(_csv.DictReader(f))

    if not rows:
        print("Trade log is empty.")
        return

    n = len(rows)
    total = sum(float(r.get("total_pnl", 0)) for r in rows)
    a_total = sum(float(r.get("bull_a_pnl", 0)) for r in rows)
    b_total = sum(float(r.get("bull_b_pnl", 0)) for r in rows)
    bear_total = sum(float(r.get("bear_pnl", 0)) for r in rows)

    pnls = [float(r.get("total_pnl", 0)) for r in rows]
    maes = [float(r.get("mae", 0)) for r in rows if r.get("mae")]
    mfes = [float(r.get("mfe", 0)) for r in rows if r.get("mfe")]

    wins = sum(1 for p in pnls if p > 0)
    losses = sum(1 for p in pnls if p < 0)

    print(f"\n{'='*65}")
    print(f"  TRADE LOG REPORT ({rows[0]['date']} → {rows[-1]['date']})")
    print(f"{'='*65}")
    print(f"""
  Trades:           {n}
  Total P&L:        ₹{total:+,.0f}
  Return:           {total/CAPITAL*100:+.2f}%
  Win/Loss:         {wins}/{losses} ({wins/n*100:.0f}% win)
  Avg P&L:          ₹{total/n:+,.0f}/day

  Strategy attribution:
    Bull_Call_A:    ₹{a_total:+,.0f} ({a_total/total*100:.0f}% of total)
    Bull_Call_B:    ₹{b_total:+,.0f} ({b_total/total*100:.0f}% of total)
    Bear_Call:      ₹{bear_total:+,.0f} ({bear_total/total*100:.0f}% of total)
""" if total != 0 else f"""
  Trades:           {n}
  Total P&L:        ₹0
""")

    if maes:
        print(f"  Intraday excursion:")
        print(f"    Avg MAE:        ₹{sum(maes)/len(maes):+,.0f}")
        print(f"    Worst MAE:      ₹{min(maes):+,.0f}")
        print(f"    Avg MFE:        ₹{sum(mfes)/len(mfes):+,.0f}")
        print(f"    Best MFE:       ₹{max(mfes):+,.0f}")
        print(f"    Avg final/MAE:  {total/n / (sum(maes)/len(maes)) * -1:.2f}x" if sum(maes) != 0 else "")

    print(f"\n  Day-by-day:")
    print(f"  {'Date':<12} {'Total':>8} {'A':>8} {'B':>8} {'Bear':>8} {'MAE':>8} {'MFE':>8} {'Cum':>10}")
    print("  " + "─" * 75)
    cum = 0
    for r in rows:
        t = float(r.get("total_pnl", 0))
        cum += t
        mae = r.get("mae", "")
        mfe = r.get("mfe", "")
        print(f"  {r['date']:<12} ₹{t:>+7,.0f} ₹{float(r.get('bull_a_pnl', 0)):>+7,.0f} "
              f"₹{float(r.get('bull_b_pnl', 0)):>+7,.0f} ₹{float(r.get('bear_pnl', 0)):>+7,.0f} "
              f"₹{float(mae) if mae else 0:>+7,.0f} ₹{float(mfe) if mfe else 0:>+7,.0f} ₹{cum:>+9,.0f}")


# ─── State ────────────────────────────────────────────────────────────────

def save_state(orders, action, spot=0, atm=0, expiry=""):
    state = {
        "timestamp": datetime.datetime.now().isoformat(),
        "action": action,
        "orders": orders,
        "spot": spot,
        "atm": atm,
        "expiry": expiry,
        "excursion": {"mae": 0, "mfe": 0, "samples": []},
    }
    STATE_FILE.write_text(json.dumps(state, indent=2, default=str))


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return None


# ─── Autonomous Loop ──────────────────────────────────────────────────────

def is_trading_day(date=None):
    d = date or datetime.date.today()
    return d.weekday() < 5 and d not in NSE_HOLIDAYS_2026


def run_cycle(live=False):
    """
    One-shot daily cycle. Run this once each morning after 9:20 AM.
    Does everything the auto morning job does, then exits.

        python live_trader.py cycle
    """
    mode = "LIVE" if live else "PAPER"
    renew_token()
    dhan = get_dhan()

    # Step 1: Close yesterday's positions and log the trade
    state = load_state()
    has_positions = (state and state.get("action") == "enter" and state.get("orders"))
    has_valid_entries = has_positions and any(
        o.get("entry_price", 0) > 0 for o in state.get("orders", []))

    if has_positions and has_valid_entries:
        log.info("Closing yesterday's positions and logging trade...")
        valid = [o for o in state["orders"]
                 if o.get("security_id") and o.get("entry_price", 0) > 0]
        exit_ltps = fetch_ltp_batch(
            list(set(o["security_id"] for o in valid)), retries=5)
        trade_row = record_exit(state, exit_ltps)
        if trade_row:
            log_trade(trade_row)
        close_all_positions(dhan, live=live)
        save_state([], "exit")
        _time.sleep(5)
    elif has_positions:
        log.warning("Previous entry had ₹0 prices (broken entry), discarding")
        save_state([], "exit")
        _time.sleep(2)
    else:
        log.info("No previous positions to close")

    # Step 2: Enter new positions
    log.info("Building order book...")
    orders, spot, atm = build_book()
    expiry = orders[0]["expiry"] if orders else ""
    print_book(orders)

    log.info("Executing orders...")
    results = execute_orders(dhan, orders, live=live)
    entered_orders = [r.get("order", {}) for r in results]

    # Verify we got real prices
    n_valid = sum(1 for o in entered_orders if o.get("entry_price", 0) > 0)
    n_total = len(entered_orders)
    if n_valid == 0:
        log.error(f"ALL entry prices are ₹0 — market may not be open yet. Try again after 9:20.")
        save_state([], "failed")
        return

    save_state(entered_orders, "enter", spot=spot, atm=atm, expiry=expiry)

    # Summary
    strat_cost = {}
    for o in entered_orders:
        if o.get("entry_price", 0) > 0:
            s = o["strategy"]
            sign = 1 if o["side"] == "BUY" else -1
            strat_cost[s] = strat_cost.get(s, 0) + sign * o["entry_price"] * o["quantity"]

    print(f"\n  {mode}: {n_valid}/{n_total} legs filled")
    print(f"  Spot: {spot:.1f}  ATM: {atm}  Expiry: {expiry}")
    for s, cost in strat_cost.items():
        print(f"    {s:<16} net debit: ₹{cost:+,.0f}")
    print(f"\n  Run 'python live_trader.py pnl' to check P&L during the day.")
    print(f"  Run 'python live_trader.py cycle' again tomorrow morning.")


def run_auto(live=False):
    """
    Autonomous daily trader. No stop-loss.

    9:25 AM every trading day:
      1. Record yesterday's trade (exit prices + excursion) to trade_log.csv
      2. Close yesterday's positions
      3. Enter new positions
      4. Save state

    Every 2 minutes during market hours (9:20-15:15):
      - Sample P&L and update MAE/MFE (intraday excursion tracking)
    """
    try:
        import schedule
    except ImportError:
        print("pip install schedule")
        sys.exit(1)

    mode = "LIVE" if live else "PAPER"
    log.info(f"AUTONOMOUS MODE ({mode}) — trades daily at 9:25 AM, NO stop-loss")
    log.info(f"Capital: ₹{CAPITAL:,}")
    log.info(f"Strategies: {len(STRATEGIES)}  Legs: {sum(len(s['legs']) for s in STRATEGIES)}")
    log.info(f"Trade log: {TRADE_LOG}")
    log.info(f"Run in tmux: tmux new -s trader 'python live_trader.py auto{' --live' if live else ''}'")

    def morning_job():
        if not is_trading_day():
            log.info(f"Not a trading day ({datetime.date.today()}), skipping")
            return

        log.info(f"=== {datetime.date.today()} — MORNING JOB ({mode}) ===")
        renew_token()

        try:
            dhan = get_dhan()

            # Step 1: Log yesterday's trade and close positions
            state = load_state()
            if state and state.get("action") == "enter" and state.get("orders"):
                log.info("Step 1: Recording yesterday's trade...")
                valid = [o for o in state["orders"]
                         if o.get("security_id") and o.get("entry_price", 0) > 0]
                if valid:
                    exit_ltps = fetch_ltp_batch(
                        list(set(o["security_id"] for o in valid)), retries=5)
                    trade_row = record_exit(state, exit_ltps)
                    if trade_row:
                        log_trade(trade_row)

                log.info("Step 2: Closing yesterday's positions...")
                close_all_positions(dhan, live=live)
                save_state([], "exit")
                _time.sleep(5)
            else:
                log.info("Step 1-2: No positions to close")

            # Step 3: Enter new positions
            log.info("Step 3: Building order book...")
            orders, spot, atm = build_book()
            expiry = orders[0]["expiry"] if orders else ""
            print_book(orders)

            log.info("Step 4: Executing orders...")
            results = execute_orders(dhan, orders, live=live)
            entered_orders = [r.get("order", {}) for r in results]
            save_state(entered_orders, "enter", spot=spot, atm=atm, expiry=expiry)
            log.info(f"Done: {len(results)} orders placed ({mode})")

        except Exception as e:
            log.error(f"Morning job failed: {e}", exc_info=True)

    def excursion_check():
        now = datetime.datetime.now()
        if not is_trading_day():
            return
        if now.hour < 9 or (now.hour == 9 and now.minute < 25):
            return
        if now.hour > 15 or (now.hour == 15 and now.minute > 20):
            return

        state = load_state()
        if not state or state.get("action") != "enter":
            return

        try:
            track_excursion()
        except Exception as e:
            log.error(f"Excursion check failed: {e}")

    schedule.every().day.at("09:25").do(morning_job)
    schedule.every(2).minutes.do(excursion_check)

    now = datetime.datetime.now()
    if (is_trading_day() and 9 <= now.hour < 15
            and (not load_state() or load_state().get("action") not in ("enter",))):
        log.info("Started during market hours with no positions — running now")
        morning_job()

    while True:
        schedule.run_pending()
        _time.sleep(30)


# ─── CLI ──────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(
        description="₹1L NIFTY Spread Trader — 3 defined-risk strategies, daily")
    ap.add_argument("action",
        choices=["cycle", "auto", "enter", "exit", "book", "pnl", "positions", "report"],
        help="cycle=daily one-shot (run each morning), auto=daemon, "
             "enter/exit=manual, book=show orders, pnl=P&L, report=analyze log")
    ap.add_argument("--live", action="store_true",
        help="Place real orders (default: paper mode)")
    args = ap.parse_args()

    if args.action == "cycle":
        run_cycle(live=args.live)
        return

    if args.action == "auto":
        run_auto(live=args.live)
        return

    if args.action == "pnl":
        show_pnl()
        return

    if args.action == "report":
        show_report()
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
            print(f"\n  LIVE MODE — real orders on ₹{CAPITAL:,} capital")
            if input("  Type YES to confirm: ") != "YES":
                print("  Aborted."); return
        orders, spot, atm = build_book()
        expiry = orders[0]["expiry"] if orders else ""
        print_book(orders)
        results = execute_orders(dhan, orders, live=args.live)
        entered_orders = [r.get("order", {}) for r in results]
        save_state(entered_orders, "enter", spot=spot, atm=atm, expiry=expiry)
        print(f"\n  {'LIVE' if args.live else 'PAPER'}: {len(results)} orders placed")


if __name__ == "__main__":
    main()
