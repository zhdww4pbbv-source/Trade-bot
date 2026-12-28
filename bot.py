"""
ORB day-trading bot for Alpaca (Opening Range Breakout on QQQ).

Modes:
  python bot.py trade   -> waits for the open, measures the first 15 minutes,
                           enters one trade (long QQQ / "short" via PSQ) with a
                           bracket order (stop-loss + take-profit), then exits.
  python bot.py close   -> near the end of the day, closes every open position.

Keys come from environment variables (GitHub Secrets):
  ALPACA_API_KEY, ALPACA_SECRET_KEY
"""

import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from alpaca.data.enums import DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, StockLatestTradeRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderClass, OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import (
    GetOrdersRequest,
    MarketOrderRequest,
    StopLossRequest,
    TakeProfitRequest,
)

# ===================== YOUR ALPACA KEYS =====================
# Paste your keys between the quotes:
API_KEY = ""
SECRET_KEY = ""
# ============================================================

# ===================== SETTINGS (safe to change) =====================
SYMBOL = "QQQ"            # what the strategy watches and trades long
INVERSE_SYMBOL = "PSQ"    # bought instead of shorting QQQ
SHORT_MODE = "inverse"    # "inverse" = buy PSQ (works under $2,000)
                          # "real"    = real short on QQQ (needs $2,000+)
MAX_DOLLARS = 1000        # max money per trade (paper account has $100k,
                          # this keeps the test realistic)
RANGE_MINUTES = 15        # opening range length
TARGET_MULTIPLE = 2.0     # take profit = 2 x range height
ENTRY_CUTOFF = "11:00"    # no new trades after this time (New York time)
PAPER = os.getenv("PAPER", "true").lower() != "false"
# =====================================================================

NY = ZoneInfo("America/New_York")
BAR = TimeFrame(5, TimeFrameUnit.Minute)


def log(msg):
    now = datetime.now(NY).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now} NY] {msg}", flush=True)


def clients():
    key = os.getenv("ALPACA_API_KEY") or API_KEY
    secret = os.getenv("ALPACA_SECRET_KEY") or SECRET_KEY
    if not key or not secret:
        sys.exit("Missing Alpaca keys: paste them at the top of bot.py")
    return (
        TradingClient(key, secret, paper=PAPER),
        StockHistoricalDataClient(key, secret),
    )


def sleep_until(when):
    while True:
        left = (when - datetime.now(timezone.utc)).total_seconds()
        if left <= 0:
            return
        time.sleep(min(left, 60))


def get_bars(data, start, end):
    req = StockBarsRequest(
        symbol_or_symbols=SYMBOL, timeframe=BAR, start=start, end=end, feed=DataFeed.IEX
    )
    result = data.get_stock_bars(req)
    try:
        return list(result.data.get(SYMBOL, []))
    except AttributeError:
        return list(result[SYMBOL])


def latest_price(data, symbol):
    req = StockLatestTradeRequest(symbol_or_symbols=symbol, feed=DataFeed.IEX)
    return float(data.get_stock_latest_trade(req)[symbol].price)


def already_traded_today(trading, since):
    orders = trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.ALL, after=since))
    return len(orders) > 0 or len(trading.get_all_positions()) > 0


def shares_for(trading, price):
    acct = trading.get_account()
    cash = float(acct.cash)
    budget = min(MAX_DOLLARS, cash * 0.95)
    return math.floor(budget / price)


def bracket(symbol, qty, side, take_profit, stop_loss):
    return MarketOrderRequest(
        symbol=symbol,
        qty=qty,
        side=side,
        time_in_force=TimeInForce.DAY,
        order_class=OrderClass.BRACKET,
        take_profit=TakeProfitRequest(limit_price=round(take_profit, 2)),
        stop_loss=StopLossRequest(stop_price=round(stop_loss, 2)),
    )


def enter_long(trading, entry, high, low):
    height = high - low
    qty = shares_for(trading, entry)
    if qty < 1:
        log("Not enough money for 1 share. Skipping.")
        return
    target = entry + TARGET_MULTIPLE * height
    log(f"LONG {qty} {SYMBOL} @~{entry:.2f} | stop {low:.2f} | target {target:.2f}")
    trading.submit_order(bracket(SYMBOL, qty, OrderSide.BUY, target, low))


def enter_short(trading, data, entry, high, low):
    height = high - low
    if SHORT_MODE == "real":
        qty = shares_for(trading, entry)
        if qty < 1:
            log("Not enough money for 1 share. Skipping.")
            return
        target = entry - TARGET_MULTIPLE * height
        log(f"SHORT {qty} {SYMBOL} @~{entry:.2f} | stop {high:.2f} | target {target:.2f}")
        trading.submit_order(bracket(SYMBOL, qty, OrderSide.SELL, target, high))
        return

    # Inverse mode: buy PSQ. Translate QQQ % distances into PSQ prices
    # (PSQ moves about -1x QQQ during the day).
    p = latest_price(data, INVERSE_SYMBOL)
    stop_pct = (high - entry) / entry
    target_pct = TARGET_MULTIPLE * height / entry
    stop = p * (1 - stop_pct)
    target = p * (1 + target_pct)
    qty = shares_for(trading, p)
    if qty < 1:
        log("Not enough money for 1 share of PSQ. Skipping.")
        return
    log(f"SHORT via {INVERSE_SYMBOL}: BUY {qty} @~{p:.2f} | stop {stop:.2f} | target {target:.2f}")
    trading.submit_order(bracket(INVERSE_SYMBOL, qty, OrderSide.BUY, target, stop))


def run_trade():
    trading, data = clients()
    clock = trading.get_clock()
    now_ny = datetime.now(NY)

    if clock.is_open:
        # Started late: find today's open from the calendar-free way
        market_open = now_ny.replace(hour=9, minute=30, second=0, microsecond=0)
    else:
        market_open = clock.next_open.astimezone(NY)
        if market_open.date() != now_ny.date():
            log("Market is closed today. Nothing to do.")
            return
    market_close = clock.next_close.astimezone(NY)

    h, m = map(int, ENTRY_CUTOFF.split(":"))
    cutoff = market_open.replace(hour=h, minute=m)
    cutoff = min(cutoff, market_close - timedelta(minutes=30))
    if now_ny >= cutoff:
        log("Too late to look for a trade today.")
        return

    range_end = market_open + timedelta(minutes=RANGE_MINUTES)
    if now_ny > range_end + timedelta(minutes=10):
        log("Started too late (GitHub delay). Skipping today to avoid stale signals.")
        return
    since = market_open - timedelta(hours=1)
    if trading.get_all_positions():
        sleep_until(market_open + timedelta(minutes=1))
        close_leftovers(trading)
        since = datetime.now(timezone.utc)

    log(f"Waiting for opening range: {market_open:%H:%M}-{range_end:%H:%M} NY")
    sleep_until(range_end + timedelta(seconds=20))

    if already_traded_today(trading, since):
        log("Already traded today (or holding a position). Stopping.")
        return

    rng = get_bars(data, market_open, range_end)
    if not rng:
        log("No data for the opening range. Stopping.")
        return
    high = max(float(b.high) for b in rng)
    low = min(float(b.low) for b in rng)
    if high <= low:
        log("Range height is zero. Stopping.")
        return
    log(f"Opening range: high {high:.2f}, low {low:.2f}")

    next_check = range_end
    while next_check + timedelta(minutes=5) <= cutoff:
        next_check += timedelta(minutes=5)
        sleep_until(next_check + timedelta(seconds=20))
        bars = [
            b for b in get_bars(data, range_end, next_check)
            if b.timestamp.astimezone(NY) + timedelta(minutes=5) <= next_check
        ]
        if not bars:
            continue
        last = bars[-1]
        close = float(last.close)
        log(f"Candle {last.timestamp.astimezone(NY):%H:%M} closed at {close:.2f}")
        if close > high:
            enter_long(trading, close, high, low)
            return
        if close < low:
            enter_short(trading, data, close, high, low)
            return

    log("No breakout before the cutoff. No trade today.")


def run_close():
    trading, _ = clients()
    clock = trading.get_clock()
    if not clock.is_open:
        log("Market is closed. Nothing to close.")
        return
    close_at = clock.next_close
    minutes_left = (close_at - datetime.now(timezone.utc)).total_seconds() / 60
    if minutes_left > 150:
        log(f"{minutes_left:.0f} minutes to the close. Not time yet.")
        return
    sleep_until(close_at - timedelta(minutes=10))
    positions = trading.get_all_positions()
    if not positions:
        log("No open positions.")
    trading.close_all_positions(cancel_orders=True)
    log(f"Closed {len(positions)} position(s) and cancelled open orders.")
    time.sleep(30)
    try:
        update_journal(trading)
    except Exception as e:  # never let the journal break the bot
        log(f"Could not update the journal: {e}")


def previous_weekday():
    d = datetime.now(NY).date() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def close_leftovers(trading):
    positions = trading.get_all_positions()
    if not positions:
        return
    log(f"Found {len(positions)} position(s) left from a previous day. Closing them now.")
    rows = load_rows()
    day = previous_weekday()
    for p in positions:
        qty = abs(float(p.qty))
        entry = float(p.avg_entry_price)
        exit_ = float(p.current_price)
        pnl = float(p.unrealized_pl)
        side = "long" if float(p.qty) > 0 else "short"
        if p.symbol == INVERSE_SYMBOL:
            side = "short"
        log(f"  {p.symbol} x{qty:g}: entry {entry:.2f}, now {exit_:.2f}, P/L {pnl:.2f}")
        if not any(r[0] == day for r in rows):
            rows.append([day, side, p.symbol, f"{qty:g}", f"{entry:.2f}", f"{exit_:.2f}", f"{pnl:.2f}"])
    trading.close_all_positions(cancel_orders=True)
    try:
        rows.sort(key=lambda r: r[0])
        with open(JOURNAL_CSV, "w", encoding="utf-8") as f:
            f.write(CSV_HEADER + "\n" + "\n".join(",".join(r) for r in rows) + "\n")
        write_readme(rows, trading)
    except Exception as e:
        log(f"Could not update the journal: {e}")


# ===================== TRADE JOURNAL (README.md) =====================
JOURNAL_CSV = "trades.csv"
JOURNAL_MD = "README.md"
CSV_HEADER = "date,direction,symbol,qty,entry,exit,pnl"


def todays_fills(trading):
    today = datetime.now(NY).replace(hour=0, minute=0, second=0, microsecond=0)
    orders = trading.get_orders(
        GetOrdersRequest(status=QueryOrderStatus.CLOSED, after=today, limit=200, nested=True)
    )
    seen, fills = set(), []
    stack = list(orders)
    while stack:
        o = stack.pop()
        stack.extend(getattr(o, "legs", None) or [])
        if o.id in seen:
            continue
        seen.add(o.id)
        qty = float(o.filled_qty or 0)
        if qty > 0 and o.filled_avg_price:
            side = "buy" if "buy" in str(o.side).lower() else "sell"
            fills.append((o.filled_at, o.symbol, side, qty, float(o.filled_avg_price)))
    fills.sort(key=lambda f: f[0])
    return fills


def summarize_day(fills):
    if SHORT_MODE == "inverse":
        while fills and fills[0][2] == "sell":
            fills = fills[1:]
    if not fills:
        return None
    symbol = fills[0][1]
    first_side = fills[0][2]
    buys = [f for f in fills if f[1] == symbol and f[2] == "buy"]
    sells = [f for f in fills if f[1] == symbol and f[2] == "sell"]
    if not buys or not sells:
        return None
    qty = min(sum(f[3] for f in buys), sum(f[3] for f in sells))
    buy_px = sum(f[3] * f[4] for f in buys) / sum(f[3] for f in buys)
    sell_px = sum(f[3] * f[4] for f in sells) / sum(f[3] for f in sells)
    pnl = (sell_px - buy_px) * qty
    if symbol == INVERSE_SYMBOL:
        direction, entry, exit_ = "short", buy_px, sell_px
    elif first_side == "sell":
        direction, entry, exit_ = "short", sell_px, buy_px
    else:
        direction, entry, exit_ = "long", buy_px, sell_px
    return direction, symbol, qty, entry, exit_, pnl


def load_rows():
    if not os.path.exists(JOURNAL_CSV):
        return []
    with open(JOURNAL_CSV, encoding="utf-8") as f:
        lines = [l.strip() for l in f if l.strip()]
    return [l.split(",") for l in lines[1:]]


def update_journal(trading):
    today = datetime.now(NY).strftime("%Y-%m-%d")
    rows = load_rows()
    if any(r[0] == today for r in rows):
        log("Journal already has today. Skipping.")
        return
    day = summarize_day(todays_fills(trading))
    if day:
        direction, symbol, qty, entry, exit_, pnl = day
        rows.append([today, direction, symbol, f"{qty:g}", f"{entry:.2f}", f"{exit_:.2f}", f"{pnl:.2f}"])
    else:
        rows.append([today, "none", "", "", "", "", "0"])
    with open(JOURNAL_CSV, "w", encoding="utf-8") as f:
        f.write(CSV_HEADER + "\n" + "\n".join(",".join(r) for r in rows) + "\n")
    write_readme(rows, trading)
    log("Journal updated.")


def money(x):
    return f"{'+' if x >= 0 else '-'}${abs(x):,.2f}"


def write_readme(rows, trading):
    trades = [r for r in rows if r[1] != "none"]
    pnls = [float(r[6]) for r in trades]
    wins = sum(1 for p in pnls if p > 0)
    total = sum(pnls)
    win_rate = (wins / len(trades) * 100) if trades else 0
    try:
        equity = float(trading.get_account().equity)
        equity_line = f"| 💼 שווי החשבון הווירטואלי | ${equity:,.2f} |"
    except Exception:
        equity_line = ""
    names = {"long": "🟢 לונג", "short": "🔴 שורט", "none": "⚪ אין עסקה"}
    out = [
        "# 🤖 יומן הבוט",
        "",
        f"_עודכן לאחרונה: {datetime.now(NY):%Y-%m-%d}_ · כסף וירטואלי בלבד",
        "",
        "## 📊 סיכום",
        "",
        "| | |",
        "|---|---|",
        f"| 💰 רווח/הפסד כולל | **{money(total)}** |",
        f"| 🔢 מספר עסקאות | {len(trades)} |",
        f"| ✅ עסקאות ברווח | {wins} |",
        f"| ❌ עסקאות בהפסד | {len(trades) - wins} |",
        f"| 🎯 אחוז הצלחה | {win_rate:.0f}% |",
        f"| 📅 ימי מסחר | {len(rows)} |",
    ]
    if equity_line:
        out.append(equity_line)
    out += [
        "",
        "## 📋 כל העסקאות (החדשות למעלה)",
        "",
        "| תאריך | כיוון | נכס | כמות | כניסה | יציאה | רווח/הפסד |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in reversed(rows):
        date, direction, symbol, qty, entry, exit_, pnl = r
        if direction == "none":
            out.append(f"| {date} | {names['none']} | | | | | — |")
            continue
        p = float(pnl)
        icon = "✅" if p > 0 else "❌"
        out.append(
            f"| {date} | {names.get(direction, direction)} | {symbol} | {qty} | "
            f"${entry} | ${exit_} | {icon} {money(p)} |"
        )
    with open(JOURNAL_MD, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "trade"
    log(f"Mode: {mode} | paper={PAPER}")
    if mode == "trade":
        run_trade()
    elif mode == "close":
        run_close()
    else:
        sys.exit(f"Unknown mode: {mode}")
