"""
Blink BTC/USD day trader.

Trades the 1-minute chart all day (long-only, spot). Every decision is made from
indicators and is logged with its reasons:

  ENTRY  (needs score >= MIN_ENTRY_SCORE, and the higher-timeframe trend is not down)
    + trend:     EMA9 > EMA21 > EMA50
    + momentum:  RSI in 50-68 and rising, MACD histogram positive and rising
    + pullback:  RSI < 35 or price under the lower Bollinger band, then a green bounce candle
    + breakout:  price above the 20-candle high on above-average volume
    + location:  price above VWAP
  EXIT
    - ATR stop (2 x ATR), moved to break-even once +1 ATR
    - sell half at +3 x ATR, trail the rest 1.5 x ATR from the peak
    - trend break (EMA9 crosses under EMA21 while in profit), RSI > 80, or max hold time
  RISK
    - position = POSITION_FRACTION of equity, daily loss limit, cooldown after exits,
      trades must clear estimated round-trip costs.

MODE: paper by default. Set TRADING_MODE=live (env var) to swap real funds.
Uses BLINK_API_KEY env var if set, else the fallback key in this file (live mode).
"""
import json
import os
import sys
import time
from datetime import datetime, timezone

import requests

# =====================================================================
#  CONFIG  (env var overrides where useful)
# =====================================================================
LIVE = os.getenv("TRADING_MODE", "paper").strip().lower() == "live"
API_KEY = os.getenv("BLINK_API_KEY", "").strip()
if not API_KEY:
    API_KEY = "blink_eg77bxnSrfk8Awv5NRC4Y1kzOmcygHT0EC9R6Y5v3NzL8P8noOXJIoxKk4Wr3WaP"   # fallback; env var BLINK_API_KEY takes priority

CHECK_INTERVAL      = 10      # seconds between cycles
POSITION_FRACTION   = 0.50    # share of total equity used per trade
MIN_ENTRY_SCORE     = 4       # out of 7 (see score_entry)
COOLDOWN_SECONDS    = 120     # pause after an exit before re-entering
MAX_HOLD_SECONDS    = 4 * 3600
MAX_TRADES_PER_DAY  = 60
DAILY_LOSS_LIMIT    = 0.03    # stop opening trades after -3% of day-start equity

ATR_STOP_MULT       = 2.0
ATR_TP_MULT         = 3.0
ATR_TRAIL_MULT      = 1.5
TP_SELL_FRACTION    = 0.50
MIN_TP_PERCENT      = 0.015   # never target less than 1.5% (must clear the 1% round-trip fee)
EST_ROUND_TRIP_COST = 0.01    # Blink fee: 0.5% per swap, 1% per round trip

MIN_TRADE_USD       = 0.01
DUST_USD            = 0.0001
PAPER_START_USD     = float(os.getenv("PAPER_START_USD", "100"))
STATE_FILE          = os.getenv("STATE_FILE", "state.json")
GRAPHQL_URL = "https://api.blink.sv/graphql"
UA = {"User-Agent": "blink-day-trader/1.0"}


# ---------------------------------------------------------------------
# MARKET DATA  — candles are dicts: t, o, h, l, c, v (oldest first)
# ---------------------------------------------------------------------
def _coinbase_candles(n):
    r = requests.get("https://api.exchange.coinbase.com/products/BTC-USD/candles",
                     params={"granularity": 60}, headers=UA, timeout=8)
    r.raise_for_status()
    rows = sorted(r.json(), key=lambda x: x[0])[-n:]
    return [dict(t=x[0], l=float(x[1]), h=float(x[2]), o=float(x[3]),
                 c=float(x[4]), v=float(x[5])) for x in rows]


def _binance_candles(n):
    r = requests.get("https://api.binance.com/api/v3/klines",
                     params={"symbol": "BTCUSDT", "interval": "1m", "limit": n},
                     headers=UA, timeout=8)
    r.raise_for_status()
    return [dict(t=x[0] / 1000, o=float(x[1]), h=float(x[2]), l=float(x[3]),
                 c=float(x[4]), v=float(x[5])) for x in r.json()]


def get_candles(n=200):
    for name, fn in (("Coinbase", _coinbase_candles), ("Binance", _binance_candles)):
        try:
            c = fn(n)
            if len(c) >= 60:
                return c
        except Exception as e:
            print(f"  candles {name}: {e}")
    return None


def get_price():
    sources = [
        ("Coinbase", "https://api.coinbase.com/v2/prices/BTC-USD/spot",
         lambda j: float(j["data"]["amount"])),
        ("Binance", "https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT",
         lambda j: float(j["price"])),
        ("CoinGecko", "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd",
         lambda j: float(j["bitcoin"]["usd"])),
    ]
    for name, url, extract in sources:
        try:
            r = requests.get(url, headers=UA, timeout=8)
            r.raise_for_status()
            return extract(r.json())
        except Exception as e:
            print(f"  price {name}: {e}")
    return None


# ---------------------------------------------------------------------
# INDICATORS (pure functions)
# ---------------------------------------------------------------------
def ema(values, period):
    k = 2 / (period + 1)
    out, e = [], values[0]
    for v in values:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def rsi(closes, period=14):
    out = [50.0] * len(closes)
    if len(closes) <= period:
        return out
    gains = losses = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    ag, al = gains / period, losses / period
    for i in range(period, len(closes)):
        if i > period:
            d = closes[i] - closes[i - 1]
            ag = (ag * (period - 1) + max(d, 0)) / period
            al = (al * (period - 1) + max(-d, 0)) / period
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def atr(candles, period=14):
    trs = []
    for i in range(1, len(candles)):
        c, p = candles[i], candles[i - 1]["c"]
        trs.append(max(c["h"] - c["l"], abs(c["h"] - p), abs(c["l"] - p)))
    recent = trs[-period:]
    return sum(recent) / len(recent)


def analyze(candles):
    """Turn candles into the indicator snapshot the strategy reasons over."""
    closes = [c["c"] for c in candles]
    e9, e21, e50 = ema(closes, 9), ema(closes, 21), ema(closes, 50)
    macd_line = [a - b for a, b in zip(ema(closes, 12), ema(closes, 26))]
    sig = ema(macd_line, 9)
    hist = [m - s for m, s in zip(macd_line, sig)]
    r = rsi(closes)
    # Bollinger(20, 2)
    w = closes[-20:]
    mid = sum(w) / 20
    sd = (sum((x - mid) ** 2 for x in w) / 20) ** 0.5
    # VWAP over the last 60 candles
    w60 = candles[-60:]
    vol = sum(c["v"] for c in w60) or 1.0
    vwap = sum((c["h"] + c["l"] + c["c"]) / 3 * c["v"] for c in w60) / vol
    prev20 = candles[-21:-1]
    avg_vol = sum(c["v"] for c in prev20) / 20
    # higher timeframe trend: 15-minute-equivalent slow EMA slope (EMA50 over 10 candles)
    slope = (e50[-1] - e50[-11]) / e50[-11]
    last = candles[-1]
    return dict(
        price=closes[-1], ema9=e9[-1], ema21=e21[-1], ema50=e50[-1],
        ema9_prev=e9[-2], ema21_prev=e21[-2],
        rsi=r[-1], rsi_prev=r[-4], macd_hist=hist[-1], macd_hist_prev=hist[-2],
        bb_lower=mid - 2 * sd, bb_upper=mid + 2 * sd, vwap=vwap,
        atr=atr(candles), high20=max(c["h"] for c in prev20),
        vol_ratio=(last["v"] / avg_vol) if avg_vol else 1.0,
        green=last["c"] > last["o"], slope50=slope,
    )


# ---------------------------------------------------------------------
# DECISIONS (pure functions)
# ---------------------------------------------------------------------
def score_entry(s):
    """Return (score, reasons, blocked_reason). Higher = better long setup."""
    # hard filter: don't buy into a clear downtrend
    if s["ema21"] < s["ema50"] and s["slope50"] < 0:
        return 0, [], "downtrend (EMA21<EMA50, slope down)"
    # costs are covered by MIN_TP_PERCENT (floors the take-profit distance); gating on
    # ATR here blocked every entry once fees were 1% round trip
    if s["rsi"] > 75:
        return 0, [], f"overbought (RSI {s['rsi']:.0f})"

    score, why = 0, []
    if s["ema9"] > s["ema21"] > s["ema50"]:
        score += 2; why.append("trend up EMA9>21>50")
    elif s["ema9"] > s["ema21"]:
        score += 1; why.append("short trend up EMA9>21")
    if 50 <= s["rsi"] <= 68 and s["rsi"] > s["rsi_prev"]:
        score += 1; why.append(f"RSI {s['rsi']:.0f} rising")
    if s["macd_hist"] > 0 and s["macd_hist"] > s["macd_hist_prev"]:
        score += 1; why.append("MACD hist positive & rising")
    if (s["rsi"] < 35 or s["price"] < s["bb_lower"]) and s["green"]:
        score += 2; why.append("oversold bounce (green candle)")
    if s["price"] > s["high20"] and s["vol_ratio"] > 1.3:
        score += 1; why.append(f"breakout on volume x{s['vol_ratio']:.1f}")
    if s["price"] > s["vwap"]:
        score += 1; why.append("above VWAP")
    return score, why, None


def decide_exit(s, pos, now):
    """pos: dict with entry, peak, stop, tp, tp_done, opened. Returns (action, reason).
    action in None | 'SELL_PART' | 'SELL_ALL'. Mutates pos peak/stop."""
    price = s["price"]
    pos["peak"] = max(pos["peak"], price)
    entry, a = pos["entry"], pos["atr"]

    # break-even stop: only once the peak is past entry + fees + 1 ATR, so the
    # new stop (entry + half the fees) is always below the market when it is set
    if pos["peak"] >= entry * (1 + EST_ROUND_TRIP_COST) + a and pos["stop"] < entry:
        pos["stop"] = entry * (1 + EST_ROUND_TRIP_COST / 2)
    if price <= pos["stop"]:
        return "SELL_ALL", f"stop hit ${pos['stop']:,.2f}"
    if pos["tp_done"]:
        trail = pos["peak"] - ATR_TRAIL_MULT * a
        if price <= max(trail, pos["stop"]):
            return "SELL_ALL", f"trailing stop ${trail:,.2f} (peak ${pos['peak']:,.2f})"
    elif price >= pos["tp"]:
        return "SELL_PART", f"take-profit ${pos['tp']:,.2f}"
    in_profit = price > entry * (1 + EST_ROUND_TRIP_COST)
    if in_profit and s["ema9"] < s["ema21"] and s["ema9_prev"] >= s["ema21_prev"]:
        return "SELL_ALL", "trend break (EMA9 crossed under EMA21)"
    if s["rsi"] > 80 and in_profit:
        return "SELL_ALL", f"RSI {s['rsi']:.0f} overheated"
    if now - pos["opened"] > MAX_HOLD_SECONDS:
        return "SELL_ALL", "max hold time reached"
    return None, ""


def net_pnl(entry, exit_price, sats):
    """Profit in USD after the Blink fee on both swaps (half the round trip each)."""
    f = EST_ROUND_TRIP_COST / 2
    cost = sats / 1e8 * entry * (1 + f)
    proceeds = sats / 1e8 * exit_price * (1 - f)
    return proceeds - cost


def new_position(price, a, now, entry_value_btc):
    tp_dist = max(ATR_TP_MULT * a, price * MIN_TP_PERCENT)
    return dict(entry=price, peak=price, atr=a, stop=price - ATR_STOP_MULT * a,
                tp=price + tp_dist, tp_done=False, opened=now)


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
# STATE  (position + daily risk counters; paper wallet in paper mode)
# ---------------------------------------------------------------------
def today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def load_state():
    base = {"pos": None, "lifetime_profit": 0.0, "trades": 0, "last_exit": 0.0,
            "day": today(), "day_start_equity": None, "day_trades": 0, "day_pnl": 0.0,
            "paper_usd": PAPER_START_USD, "paper_sats": 0}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                base.update(json.load(f))
        except Exception as e:
            print(f"  state load: {e}")
    return base


def save_state(st):
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f, indent=2)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        print(f"  state save: {e}")


# ---------------------------------------------------------------------
# WALLET LAYER  (live = Blink, paper = simulated in state)
# ---------------------------------------------------------------------
def read_wallets(st):
    """-> (btc_id, usd_id, sats, usd_cents) or None"""
    if LIVE:
        return get_wallets()
    return "paper-btc", "paper-usd", int(st["paper_sats"]), int(round(st["paper_usd"] * 100))


def do_buy(st, usd_id, btc_id, cents, price):
    if LIVE:
        return swap_usd_to_btc(usd_id, btc_id, cents)
    st["paper_usd"] -= cents / 100
    st["paper_sats"] += int(cents / 100 / price * 1e8 * (1 - EST_ROUND_TRIP_COST / 2))
    return True


def do_sell(st, btc_id, usd_id, sats, price):
    if LIVE:
        return swap_btc_to_usd(btc_id, usd_id, sats)
    st["paper_sats"] -= sats
    st["paper_usd"] += sats / 1e8 * price * (1 - EST_ROUND_TRIP_COST / 2)
    return True


# ---------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------
def roll_day(st, equity):
    if st["day"] != today() or st["day_start_equity"] is None:
        st.update(day=today(), day_start_equity=equity, day_trades=0, day_pnl=0.0)
        save_state(st)


def main():
    print("=" * 64)
    print(f"  Blink BTC/USD Day Trader   [{'LIVE - REAL MONEY' if LIVE else 'PAPER'}]")
    print("=" * 64)
    if LIVE and not API_KEY:
        print("TRADING_MODE=live but BLINK_API_KEY is not set. Exiting.")
        sys.exit(1)
    if not LIVE:
        print(f"  paper wallet starts at ${PAPER_START_USD:.2f}. "
              "Set TRADING_MODE=live to trade for real.")

    st = load_state()
    print(f"Running. Cycle every {CHECK_INTERVAL}s.\n")

    while True:
        try:
            candles = get_candles()
            price = get_price()
            if not candles or price is None:
                print("  no market data - retry in 30s")
                time.sleep(30)
                continue
            candles[-1] = dict(candles[-1], c=price,
                               h=max(candles[-1]["h"], price), l=min(candles[-1]["l"], price))
            s = analyze(candles)

            w = read_wallets(st)
            if w is None:
                print("  wallet read failed - retry")
                time.sleep(CHECK_INTERVAL)
                continue
            btc_id, usd_id, sats, cents = w
            btc_usd, usd = sats / 1e8 * price, cents / 100
            equity = btc_usd + usd
            roll_day(st, equity)
            now = time.time()

            # reconcile: state vs wallet
            holding = btc_usd >= DUST_USD
            if holding and not st["pos"]:
                print(f"  adopting ${btc_usd:.2f} BTC found in wallet at ${price:,.2f}")
                st["pos"] = new_position(price, s["atr"], now, btc_usd)
                save_state(st)
            elif not holding and st["pos"]:
                print("  state had a position but wallet is empty - resetting")
                st["pos"] = None
                save_state(st)

            pos = st["pos"]
            print(f"[{time.strftime('%H:%M:%S')}] ${price:,.2f} RSI {s['rsi']:.0f} "
                  f"EMA9/21/50 {s['ema9']:,.0f}/{s['ema21']:,.0f}/{s['ema50']:,.0f} "
                  f"ATR ${s['atr']:.1f} | equity ${equity:.2f} day {st['day_pnl']:+.4f} "
                  f"trades {st['day_trades']}")

            if pos:
                action, reason = decide_exit(s, pos, now)
                save_state(st)
                if action:
                    sell = sats if action == "SELL_ALL" else int(sats * TP_SELL_FRACTION)
                    print(f"  SELL {action} {sell} sats @ ${price:,.2f}: {reason}")
                    if do_sell(st, btc_id, usd_id, sell, price):
                        pnl = net_pnl(pos["entry"], price, sell)
                        st["day_pnl"] += pnl
                        st["lifetime_profit"] += pnl
                        st["trades"] += 1
                        st["day_trades"] += 1
                        if action == "SELL_ALL":
                            st["pos"] = None
                            st["last_exit"] = now
                        else:
                            pos["tp_done"] = True
                        save_state(st)
                        print(f"  done, net P&L (after fees) ${pnl:+.4f}")
                    else:
                        print("  sell failed - will retry")
                else:
                    print(f"  holding: entry ${pos['entry']:,.2f} stop ${pos['stop']:,.2f} "
                          f"tp ${pos['tp']:,.2f}{' (trailing)' if pos['tp_done'] else ''}")
            else:
                blocked = None
                if st["day_trades"] >= MAX_TRADES_PER_DAY:
                    blocked = "daily trade cap"
                elif st["day_pnl"] <= -DAILY_LOSS_LIMIT * st["day_start_equity"]:
                    blocked = "daily loss limit hit - paused until 00:00 UTC"
                elif now - st["last_exit"] < COOLDOWN_SECONDS:
                    blocked = "cooldown after last exit"
                if not blocked:
                    score, why, blocked = score_entry(s)
                if blocked:
                    print(f"  no entry: {blocked}")
                elif score >= MIN_ENTRY_SCORE:
                    spend = min(usd, equity * POSITION_FRACTION)
                    if spend < MIN_TRADE_USD:
                        print("  signal but not enough USD")
                    else:
                        print(f"  BUY ${spend:.2f} @ ${price:,.2f} score {score}: {'; '.join(why)}")
                        if do_buy(st, usd_id, btc_id, int(spend * 100), price):
                            st["pos"] = new_position(price, s["atr"], now, spend)
                            st["trades"] += 1
                            st["day_trades"] += 1
                            save_state(st)
                            p = st["pos"]
                            print(f"  done. stop ${p['stop']:,.2f} target ${p['tp']:,.2f}")
                        else:
                            print("  buy failed - unchanged")
                else:
                    print(f"  watching: score {score}/{MIN_ENTRY_SCORE} ({'; '.join(why) or 'nothing'})")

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
