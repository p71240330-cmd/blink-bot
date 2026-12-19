"""
Blink BTC/USD bot — simplified, cloud-ready.
Same strategy as before. Auto-detects mode:
  - in VS Code terminal      -> interactive prompts (local)
  - on Railway/VPS (no TTY)  -> non-interactive (cloud)
"""
import json
import os
import sys
import time
from collections import deque
import requests

# =====================================================================
#  CONFIG
# =====================================================================
# Auto-detect: no terminal = cloud mode (no input() prompts)
CLOUD_MODE = not sys.stdin.isatty()

LIVE = True   # True = real swaps. False = simulate only (paper)

# API key: read from BLINK_API_KEY env var first. Falls back to hardcoded
# value for local convenience. On Railway, set BLINK_API_KEY in Variables
# tab so this fallback is never used.
API_KEY = os.getenv("BLINK_API_KEY", "").strip()
if not API_KEY:
    API_KEY = "blink_eg77bxnSrfk8Awv5NRC4Y1kzOmcygHT0EC9R6Y5v3NzL8P8noOXJIoxKk4Wr3WaP"

# Strategy
BUY_FRACTION        = 0.50   # spend this share of USD per dip-buy
SELL_FRACTION       = 0.70   # sell this share of BTC at first take-profit
BUY_DIP_PERCENT     = 0.02   # buy at 2% below 24h high
TAKE_PROFIT_PERCENT = 0.03   # first sell at +3% from entry
TRAIL_PERCENT       = 0.02   # sell remaining after TP if drops 2% from peak
STOP_LOSS_PERCENT   = 0.10   # sell everything at -10% from entry
PROFIT_TARGET_USD   = 2.00   # session profit target

# Housekeeping
MIN_POSITION_USD    = 0.00001   # BTC worth less than this = dust
MIN_TRADE_USD       = 0.00001   # skip buys smaller than this
CHECK_INTERVAL      = 15     # seconds between cycles
STATE_FILE          = "state.json"

GRAPHQL_URL = "https://api.blink.sv/graphql"


# ---------------------------------------------------------------------
# PRICE FEED — 3 sources, first responder wins
# ---------------------------------------------------------------------
PROVIDERS = [
    ("Coinbase", "https://api.coinbase.com/v2/prices/BTC-USD/spot",
     lambda j: float(j["data"]["amount"])),
    ("Binance", "https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT",
     lambda j: float(j["price"])),
    ("CoinGecko", "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd",
     lambda j: float(j["bitcoin"]["usd"])),
]


def get_price():
    for name, url, extract in PROVIDERS:
        try:
            r = requests.get(url, timeout=8)
            r.raise_for_status()
            return extract(r.json())
        except Exception as e:
            print(f"  price {name}: {e}")
    return None


# ---------------------------------------------------------------------
# 24h HIGH
# ---------------------------------------------------------------------
_history = deque()


def load_history():
    try:
        r = requests.get("https://api.binance.com/api/v3/klines",
                         params={"symbol": "BTCUSDT", "interval": "1h", "limit": 24},
                         timeout=10)
        r.raise_for_status()
        for row in r.json():
            _history.append((row[0] / 1000, float(row[2])))   # row[2] = high
        return True
    except Exception as e:
        print(f"  history: {e}")
        return False


def add_price(price):
    now = time.time()
    _history.append((now, price))
    cutoff = now - 24 * 3600
    while _history and _history[0][0] < cutoff:
        _history.popleft()


def high_24h():
    return max((p for _, p in _history), default=0.0)


# ---------------------------------------------------------------------
# BLINK GRAPHQL
# ---------------------------------------------------------------------
def gql(query, variables=None):
    try:
        r = requests.post(GRAPHQL_URL,
                          json={"query": query, "variables": variables},
                          headers={"Content-Type": "application/json",
                                   "X-API-KEY": API_KEY},
                          timeout=15)
        data = r.json()
    except Exception as e:
        print(f"  blink: {e}")
        return None
    if data.get("errors"):
        print(f"  blink errors: {data['errors']}")
        return None
    return data.get("data")


def get_wallets():
    d = gql("query { me { defaultAccount { wallets { id walletCurrency balance } } } }")
    if not d:
        return None
    try:
        ws = d["me"]["defaultAccount"]["wallets"]
        btc = next(w for w in ws if w["walletCurrency"] == "BTC")
        usd = next(w for w in ws if w["walletCurrency"] == "USD")
        return btc["id"], usd["id"], int(btc["balance"]), int(usd["balance"])
    except (StopIteration, KeyError, TypeError):
        return None


def swap_usd_to_btc(usd_id, btc_id, cents):
    d = gql("""
        mutation($i: IntraLedgerUsdPaymentSendInput!) {
            intraLedgerUsdPaymentSend(input: $i) { status errors { message } }
        }
    """, {"i": {"walletId": usd_id, "recipientWalletId": btc_id, "amount": int(cents)}})
    if not d:
        return False
    p = d.get("intraLedgerUsdPaymentSend") or {}
    if p.get("errors"):
        print(f"  blink: {p['errors']}")
        return False
    return p.get("status") in ("SUCCESS", "PENDING")


def swap_btc_to_usd(btc_id, usd_id, sats):
    d = gql("""
        mutation($i: IntraLedgerPaymentSendInput!) {
            intraLedgerPaymentSend(input: $i) { status errors { message } }
        }
    """, {"i": {"walletId": btc_id, "recipientWalletId": usd_id, "amount": int(sats)}})
    if not d:
        return False
    p = d.get("intraLedgerPaymentSend") or {}
    if p.get("errors"):
        print(f"  blink: {p['errors']}")
        return False
    return p.get("status") in ("SUCCESS", "PENDING")


# ---------------------------------------------------------------------
# STATE
# ---------------------------------------------------------------------
def load_state():
    base = {
        "in_position": False, "entry_price": None, "peak_price": None,
        "tp_done": False, "session_profit": 0.0, "lifetime_profit": 0.0,
        "trades": 0,
    }
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                base.update(json.load(f))
        except Exception as e:
            print(f"  state load: {e}")
    return base


def save_state(st):
    if not LIVE:
        return
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f, indent=2)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        print(f"  state save: {e}")


# ---------------------------------------------------------------------
# PROMPT HELPER — returns default in cloud mode (no blocking)
# ---------------------------------------------------------------------
def ask(prompt, default=""):
    if CLOUD_MODE:
        return default
    try:
        return input(prompt).strip() or default
    except EOFError:
        return default


# ---------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------
def main():
    mode = "LIVE" if LIVE else "PAPER"
    where = "CLOUD" if CLOUD_MODE else "LOCAL"
    print("=" * 64)
    print(f"  Blink BTC/USD Bot   [{mode}]  [{where}]")
    print("=" * 64)
    print(f"  BUY: {BUY_FRACTION*100:.0f}% of USD at -{BUY_DIP_PERCENT*100:.1f}% from 24h high")
    print(f"  TP : {SELL_FRACTION*100:.0f}% at +{TAKE_PROFIT_PERCENT*100:.1f}%, "
          f"rest trails {TRAIL_PERCENT*100:.1f}% from peak")
    print(f"  SL : -{STOP_LOSS_PERCENT*100:.1f}% from entry")
    print(f"  Goal: ${PROFIT_TARGET_USD:.2f} session profit")
    print("=" * 64)

    if LIVE and not CLOUD_MODE:
        print("⚠️  LIVE MODE — REAL MONEY")
        if input("Type YES to proceed: ").strip() != "YES":
            print("Cancelled.")
            return
        print()

    print("Loading 24h history...")
    if load_history():
        print(f"  loaded, 24h high = ${high_24h():,.2f}")
    else:
        print("  will build history as it runs")
    print()

    print("Fetching price...")
    price = None
    for _ in range(5):
        price = get_price()
        if price:
            break
        time.sleep(5)
    if price is None:
        print("Could not fetch price.")
        return

    w = get_wallets()
    if w is None:
        print("Could not read wallets — check API key.")
        return
    btc_id, usd_id, btc_sats, usd_cents = w
    btc_value = btc_sats / 1e8 * price
    print(f"  BTC: {btc_sats} sats (${btc_value:.2f})")
    print(f"  USD: ${usd_cents/100:.2f}")
    print()

    st = load_state()
    holding = btc_value >= MIN_POSITION_USD

    # Startup reconciliation
    if holding and not st["in_position"]:
        print(f"  📌 Wallet has ${btc_value:.2f} BTC — taking over management.")
        st["in_position"] = True
        if st["entry_price"] is None:
            ans = ask(f"  Your average entry price in USD? [Enter = ${price:,.2f}]: ", "")
            try:
                st["entry_price"] = float(ans.replace(",", "").replace("$", "")) if ans else price
            except ValueError:
                st["entry_price"] = price
            st["peak_price"] = max(st["entry_price"], price)
        save_state(st)
    elif not holding and st["in_position"]:
        print("  ⚠️ State says BTC but wallet has none — resetting to USD")
        st.update(in_position=False, entry_price=None, peak_price=None, tp_done=False)
        save_state(st)

    print(f"\nRunning. Check every {CHECK_INTERVAL}s. Ctrl+C to stop.\n")

    while True:
        try:
            price = get_price()
            if price is None:
                print("  no price — sleep 60s")
                time.sleep(60)
                continue

            add_price(price)
            h24 = high_24h()

            w = get_wallets()
            if w is None:
                print("  wallet read failed — retry in 30s")
                time.sleep(CHECK_INTERVAL)
                continue

            btc_id, usd_id, btc_sats, usd_cents = w
            btc_usd = btc_sats / 1e8 * price
            usd = usd_cents / 100
            pos = "BTC" if st["in_position"] else "USD"

            print(f"[{time.strftime('%H:%M:%S')}] ${price:,.2f}  "
                  f"24hH ${h24:,.2f}  {pos}  "
                  f"session ${st['session_profit']:+.2f}  "
                  f"life ${st['lifetime_profit']:+.2f}  "
                  f"trades {st['trades']}")
            print(f"  wallet: {btc_sats} sats (${btc_usd:.2f}) + "
                  f"${usd:.2f} = ${btc_usd+usd:.2f}")

            # -------- BUY branch --------
            if not st["in_position"]:
                dip_target = h24 * (1 - BUY_DIP_PERCENT)
                if price <= dip_target and usd_cents >= int(MIN_TRADE_USD * 100):
                    spend = int(usd_cents * BUY_FRACTION)
                    print(f"  🟡 BUY ${spend/100:.2f} @ ${price:,.2f}  "
                          f"(dip <= ${dip_target:,.2f})")
                    if LIVE:
                        ok = swap_usd_to_btc(usd_id, btc_id, spend)
                    else:
                        print("  [DRY] swap skipped")
                        ok = True
                    if ok:
                        st.update(in_position=True, entry_price=price,
                                  peak_price=price, tp_done=False)
                        st["trades"] += 1
                        save_state(st)
                        print("  ✅ Bought")
                    else:
                        print("  ❗ swap failed — unchanged")
                else:
                    print(f"  ⏳ waiting for dip <= ${dip_target:,.2f}")

            # -------- SELL branch --------
            else:
                entry = st["entry_price"] or price
                peak = st["peak_price"] or entry
                if price > peak:
                    peak = price
                    st["peak_price"] = peak
                    save_state(st)

                tp_price = entry * (1 + TAKE_PROFIT_PERCENT)
                sl_price = entry * (1 - STOP_LOSS_PERCENT)

                triggered = None
                if price <= sl_price:
                    triggered = "STOP_LOSS"
                elif not st["tp_done"] and price >= tp_price:
                    triggered = "TAKE_PROFIT"
                elif st["tp_done"]:
                    trail_price = max(peak * (1 - TRAIL_PERCENT), entry)
                    if price <= trail_price:
                        triggered = "TRAIL_EXIT"

                if triggered == "STOP_LOSS":
                    print(f"  🔴 STOP LOSS @ ${price:,.2f}  (entry ${entry:,.2f})")
                    if LIVE:
                        ok = swap_btc_to_usd(btc_id, usd_id, btc_sats)
                    else:
                        print(f"  [DRY] sell {btc_sats} sats")
                        ok = True
                    if ok:
                        pnl = (price - entry) * btc_sats / 1e8
                        st["session_profit"] += pnl
                        st["lifetime_profit"] += pnl
                        st["trades"] += 1
                        st.update(in_position=False, entry_price=None,
                                  peak_price=None, tp_done=False)
                        save_state(st)
                        print(f"  ✅ Sold, P&L ${pnl:+.2f}")

                elif triggered == "TAKE_PROFIT":
                    sell_sats = int(btc_sats * SELL_FRACTION)
                    print(f"  🟢 TAKE PROFIT @ ${price:,.2f}  "
                          f"(target ${tp_price:,.2f}, selling {SELL_FRACTION*100:.0f}%)")
                    if LIVE:
                        ok = swap_btc_to_usd(btc_id, usd_id, sell_sats)
                    else:
                        print(f"  [DRY] sell {sell_sats} sats")
                        ok = True
                    if ok:
                        pnl = (price - entry) * sell_sats / 1e8
                        st["session_profit"] += pnl
                        st["lifetime_profit"] += pnl
                        st["trades"] += 1
                        st["tp_done"] = True
                        save_state(st)
                        print(f"  ✅ Sold, P&L ${pnl:+.2f}")

                        if st["session_profit"] >= PROFIT_TARGET_USD:
                            print(f"\n  💰 SESSION TARGET: ${st['session_profit']:.2f}")
                            if CLOUD_MODE:
                                st["session_profit"] = 0.0
                                save_state(st)
                                print("  ▶️  auto-continue (cloud mode)")
                            else:
                                if ask("  Continue trading? [y/n]: ", "n").lower() == "y":
                                    st["session_profit"] = 0.0
                                    save_state(st)
                                    print("  ▶️  continuing")
                                else:
                                    print("  Stopped.")
                                    return

                elif triggered == "TRAIL_EXIT":
                    trail_price = max(peak * (1 - TRAIL_PERCENT), entry)
                    print(f"  🟢 TRAIL EXIT @ ${price:,.2f}  "
                          f"(peak ${peak:,.2f}, trail ${trail_price:,.2f})")
                    if LIVE:
                        ok = swap_btc_to_usd(btc_id, usd_id, btc_sats)
                    else:
                        print(f"  [DRY] sell {btc_sats} sats")
                        ok = True
                    if ok:
                        pnl = (price - entry) * btc_sats / 1e8
                        st["session_profit"] += pnl
                        st["lifetime_profit"] += pnl
                        st["trades"] += 1
                        st.update(in_position=False, entry_price=None,
                                  peak_price=None, tp_done=False)
                        save_state(st)
                        print(f"  ✅ Sold, P&L ${pnl:+.2f}")

                else:
                    if st["tp_done"]:
                        trail_price = max(peak * (1 - TRAIL_PERCENT), entry)
                        print(f"  ⏳ trailing: sell <= ${trail_price:,.2f}  "
                              f"(peak ${peak:,.2f})  SL<=${sl_price:,.2f}")
                    else:
                        print(f"  ⏳ TP>={tp_price:,.2f}  SL<={sl_price:,.2f}")

            time.sleep(CHECK_INTERVAL)

        except KeyboardInterrupt:
            raise
        except Exception as e:
            print(f"  cycle error: {e}")
            time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n\nStopped.")
