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
    key = os.environ["ALPACA_API_KEY"]
    secret = os.environ["ALPACA_SECRET_KEY"]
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


def already_traded_today(trading, market_open):
    orders = trading.get_orders(
        GetOrdersRequest(status=QueryOrderStatus.ALL, after=market_open - timedelta(hours=1))
    )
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
    log(f"Waiting for opening range: {market_open:%H:%M}-{range_end:%H:%M} NY")
    sleep_until(range_end + timedelta(seconds=20))

    if already_traded_today(trading, market_open):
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
    if minutes_left > 40:
        log(f"{minutes_left:.0f} minutes to the close. Not time yet.")
        return
    sleep_until(close_at - timedelta(minutes=10))
    positions = trading.get_all_positions()
    if not positions:
        log("No open positions.")
    trading.close_all_positions(cancel_orders=True)
    log(f"Closed {len(positions)} position(s) and cancelled open orders.")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "trade"
    log(f"Mode: {mode} | paper={PAPER}")
    if mode == "trade":
        run_trade()
    elif mode == "close":
        run_close()
    else:
        sys.exit(f"Unknown mode: {mode}")
