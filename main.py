#!/usr/bin/env python3
"""NVDA paper-trading simulator powered by Twelve Data.

This program never submits real orders. It simulates switching between a
10-share NVDA position and cash using a simple, illustrative trend strategy.
"""

import json
import os
import sys
import tempfile
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

BASE_URL = "https://api.twelvedata.com"
TZ = ZoneInfo("America/New_York")
STATE_FILE = Path("portfolio_state.json")
OUTPUT_DIR = Path("output")
REPORT_FILE = OUTPUT_DIR / "report.md"
DEFAULT_INITIAL_SHARES = 10.0
DAILY_BARS = 30  # About six calendar weeks of trading sessions


def api_get(endpoint, params, api_key):
    request_params = {**params, "apikey": api_key}
    response = requests.get(f"{BASE_URL}/{endpoint}", params=request_params, timeout=30)
    response.raise_for_status()
    data = response.json()
    if isinstance(data, dict) and data.get("status") == "error":
        raise RuntimeError(data.get("message", str(data)))
    if isinstance(data, dict) and "code" in data and "message" in data and "values" not in data:
        raise RuntimeError(f"Twelve Data API error {data['code']}: {data['message']}")
    return data


def get_market_data(ticker, api_key):
    daily = api_get("time_series", {
        "symbol": ticker, "interval": "1day", "outputsize": DAILY_BARS,
        "order": "desc", "format": "JSON"
    }, api_key)
    intraday = api_get("time_series", {
        "symbol": ticker, "interval": "5min", "outputsize": 2,
        "order": "desc", "format": "JSON", "timezone": "America/New_York"
    }, api_key)
    quote = api_get("quote", {"symbol": ticker, "format": "JSON"}, api_key)

    if "values" not in daily or len(daily["values"]) < 20:
        raise RuntimeError("Twelve Data returned fewer than 20 daily bars; cannot calculate SMA20.")
    if "values" not in intraday or not intraday["values"]:
        raise RuntimeError("Twelve Data did not return recent 5-minute bars.")
    if not isinstance(quote, dict) or not quote.get("close"):
        raise RuntimeError(f"Twelve Data quote response did not include a current price: {quote}")

    # API returns newest first; indicators are calculated oldest to newest.
    daily_values = list(reversed(daily["values"]))
    closes = [float(row["close"]) for row in daily_values]
    intraday_values = intraday["values"]
    current_bar = intraday_values[0]
    prior_bar = intraday_values[1] if len(intraday_values) > 1 else None

    price = float(quote["close"])
    previous_close = float(quote.get("previous_close") or daily_values[-2]["close"])
    quote_change_pct = float(quote.get("percent_change") or ((price / previous_close - 1) * 100))
    intraday_change_pct = None
    if prior_bar:
        prior_intraday_close = float(prior_bar["close"])
        current_intraday_close = float(current_bar["close"])
        if prior_intraday_close:
            intraday_change_pct = (current_intraday_close / prior_intraday_close - 1) * 100

    sma5 = sum(closes[-5:]) / 5
    sma20 = sum(closes[-20:]) / 20
    rsi14 = calculate_rsi(closes, 14)

    return {
        "name": quote.get("name", ticker),
        "currency": quote.get("currency", "USD"),
        "price": price,
        "previous_close": previous_close,
        "quote_change_pct": quote_change_pct,
        "sma5": sma5,
        "sma20": sma20,
        "rsi14": rsi14,
        "intraday_change_pct": intraday_change_pct,
        "daily_last_date": daily_values[-1].get("datetime", "unknown"),
        "intraday_last_time": current_bar.get("datetime", "unknown"),
        "daily_bars": len(closes),
        "volume": quote.get("volume", "N/A"),
    }


def calculate_rsi(closes, period=14):
    changes = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    recent = changes[-period:]
    gains = [max(change, 0) for change in recent]
    losses = [max(-change, 0) for change in recent]
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def choose_signal(market):
    price = market["price"]
    sma5 = market["sma5"]
    sma20 = market["sma20"]
    rsi = market["rsi14"]
    intraday = market["intraday_change_pct"]

    # Conservative, educational rules; not a predictive model.
    if price < sma20 or (sma5 < sma20 and rsi < 45) or (rsi >= 75 and intraday is not None and intraday < 0):
        return "SELL", "Price/trend weakness or an overbought reversal condition."
    if price > sma20 and sma5 > sma20 and 40 <= rsi <= 65 and intraday is not None and intraday > 0:
        return "BUY", "Price is above SMA20, SMA5 is above SMA20, RSI is moderate, and 5-minute momentum is positive."
    return "HOLD", "The indicators do not agree strongly enough to enter or exit."


def load_or_initialize_state(ticker, price, initial_shares, initial_purchase_value):
    if STATE_FILE.exists():
        state = json.loads(STATE_FILE.read_text())
        if state.get("ticker") != ticker:
            raise RuntimeError(
                f"portfolio_state.json belongs to {state.get('ticker')}, not {ticker}. "
                "Use a separate state file/repository for another ticker, or reset the state deliberately."
            )
        # One-time migration for portfolios created before purchase value was an input.
        # The supplied total cost becomes the starting cost basis for existing shares.
        if "initial_purchase_value" not in state:
            held_shares = float(state.get("shares", 0.0))
            if held_shares > 0 and initial_purchase_value <= 0:
                raise ValueError(
                    "This existing portfolio has no purchase-cost record. Set INITIAL_PURCHASE_VALUE "
                    "to the total amount originally paid for the shares, then rerun."
                )
            state["initial_purchase_value"] = initial_purchase_value
            state["initial_equity"] = initial_purchase_value + float(state.get("cash", 0.0))
            state["average_cost"] = (initial_purchase_value / held_shares) if held_shares > 0 else 0.0
            save_state(state)
        return state, False

    state = {
        "ticker": ticker,
        "cash": 0.0,
        "shares": initial_shares,
        "average_cost": (initial_purchase_value / initial_shares) if initial_shares > 0 else 0.0,
        "initial_shares": initial_shares,
        "initial_purchase_value": initial_purchase_value,
        "initial_equity": initial_purchase_value,
        "realized_pnl": 0.0,
        "last_trade": None,
        "initialized_at": datetime.now(TZ).isoformat(),
    }
    return state, True


def execute_paper_trade(state, signal, price):
    shares = float(state["shares"])
    cash = float(state["cash"])
    trade = "No simulated trade"
    now = datetime.now(TZ).isoformat()

    if signal == "SELL" and shares > 0:
        proceeds = shares * price
        pnl = (price - float(state["average_cost"])) * shares
        state["cash"] = cash + proceeds
        state["shares"] = 0.0
        state["realized_pnl"] = float(state["realized_pnl"]) + pnl
        state["average_cost"] = 0.0
        state["last_trade"] = now
        trade = f"SOLD {shares:.6f} shares at {price:.2f}; realized P/L {pnl:+.2f}"
    elif signal == "BUY" and cash > 0:
        bought = cash / price
        state["shares"] = shares + bought
        state["cash"] = 0.0
        state["average_cost"] = price
        state["last_trade"] = now
        trade = f"BOUGHT {bought:.6f} shares at {price:.2f}"
    elif signal == "BUY" and shares > 0:
        trade = "No trade: simulator is already holding shares and has no cash to deploy."
    elif signal == "SELL" and shares <= 0:
        trade = "No trade: simulator is already in cash."

    return state, trade


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="portfolio_state_", suffix=".json", dir=str(STATE_FILE.parent))
    try:
        with os.fdopen(fd, "w") as temp_file:
            json.dump(state, temp_file, indent=2)
            temp_file.write("\n")
        os.replace(temp_name, STATE_FILE)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def write_report(ticker, market, signal, reason, trade, state, skipped=False):
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(TZ)
    price = market["price"]
    shares = float(state["shares"])
    cash = float(state["cash"])
    equity = cash + shares * price
    total_pnl = equity - float(state["initial_equity"])
    pnl_pct = (total_pnl / float(state["initial_equity"]) * 100) if state["initial_equity"] else 0
    intraday = market["intraday_change_pct"]
    intraday_text = f"{intraday:+.2f}%" if intraday is not None else "N/A"

    status = "SKIPPED" if skipped else signal
    lines = [
        f"## {ticker} Paper-Trading Report",
        "",
        f"**Run time:** {now.strftime('%Y-%m-%d %I:%M:%S %p %Z')}  ",
        f"**Status / signal:** {status}  ",
        f"**Signal explanation:** {reason}",
        "",
        "### Market snapshot",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Latest quote | {market['currency']} {price:,.2f} |",
        f"| Change vs. previous close | {market['quote_change_pct']:+.2f}% |",
        f"| Recent 5-minute movement | {intraday_text} |",
        f"| SMA 5 (daily) | {market['sma5']:,.2f} |",
        f"| SMA 20 (daily) | {market['sma20']:,.2f} |",
        f"| RSI 14 (daily) | {market['rsi14']:.1f} |",
        f"| Latest daily bar | {market['daily_last_date']} |",
        f"| Latest 5-minute bar | {market['intraday_last_time']} |",
        f"| Daily bars analyzed | {market['daily_bars']} |",
        "",
        "### Paper portfolio",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Starting position | {state['initial_shares']:.4f} shares |",
        f"| Initial purchase value | {market['currency']} {float(state.get('initial_purchase_value', state['initial_equity'])):,.2f} |",
        f"| Average purchase cost | {market['currency']} {float(state['average_cost']):,.2f} per share |",
        f"| Shares held | {shares:.6f} |",
        f"| Cash | {market['currency']} {cash:,.2f} |",
        f"| Portfolio value | {market['currency']} {equity:,.2f} |",
        f"| Starting value | {market['currency']} {float(state['initial_equity']):,.2f} |",
        f"| Total simulated P/L | {market['currency']} {total_pnl:+,.2f} ({pnl_pct:+.2f}%) |",
        f"| Realized P/L | {market['currency']} {float(state['realized_pnl']):+,.2f} |",
        f"| Last simulated trade | {state.get('last_trade') or 'None'} |",
        "",
        "### Simulator action",
        "",
        trade,
        "",
        "> **Paper trading only.** No real orders are placed. The strategy is a simple educational heuristic, excludes commissions, taxes, slippage, and fractional-share restrictions, and is not a reliable prediction of future prices.",
        "",
    ]
    json_report = {
        "ticker": ticker,
        "run_time": now.isoformat(),
        "status": "SKIPPED" if skipped else "SUCCESS",
        "signal": status,
        "signal_reason": reason,
        "market": {
            "currency": market["currency"],
            "latest_price": price,
            "previous_close": market["previous_close"],
            "daily_change_percent": market["quote_change_pct"],
            "five_minute_change_percent": intraday,
            "sma_5": market["sma5"],
            "sma_20": market["sma20"],
            "rsi_14": market["rsi14"],
            "latest_daily_bar": market["daily_last_date"],
            "latest_five_minute_bar": market["intraday_last_time"],
            "daily_bars_analyzed": market["daily_bars"],
            "volume": market["volume"],
        },
        "portfolio": {
            "initial_shares": float(state["initial_shares"]),
            "initial_purchase_value": float(state.get("initial_purchase_value", state["initial_equity"])),
            "average_purchase_cost_per_share": float(state["average_cost"]),
            "shares_held": shares,
            "cash": cash,
            "market_value": shares * price,
            "total_portfolio_value": equity,
            "initial_equity": float(state["initial_equity"]),
            "realized_profit_loss": float(state["realized_pnl"]),
            "total_profit_loss": total_pnl,
            "total_profit_loss_percent": pnl_pct,
            "last_trade": state.get("last_trade"),
        },
        "simulated_action": trade,
        "paper_trading_only": True,
    }
    json_path = OUTPUT_DIR / "report.json"
    json_path.write_text(json.dumps(json_report, indent=2) + "\n", encoding="utf-8")
    REPORT_FILE.write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))


def main():
    ticker = os.getenv("STOCK_TICKER", "NVDA").strip().upper() or "NVDA"
    api_key = os.getenv("TWELVE_DATA_API_KEY")
    market_hours_only = os.getenv("MARKET_HOURS_ONLY", "false").lower() == "true"
    try:
        initial_shares = float(os.getenv("INITIAL_SHARES", str(DEFAULT_INITIAL_SHARES)))
    except ValueError as exc:
        raise ValueError("INITIAL_SHARES must be a non-negative number.") from exc
    if initial_shares < 0:
        raise ValueError("INITIAL_SHARES must be zero or greater.")
    try:
        initial_purchase_value = float(os.getenv("INITIAL_PURCHASE_VALUE", "0"))
    except ValueError as exc:
        raise ValueError("INITIAL_PURCHASE_VALUE must be a non-negative number.") from exc
    if initial_purchase_value < 0:
        raise ValueError("INITIAL_PURCHASE_VALUE must be zero or greater.")
    if initial_shares > 0 and initial_purchase_value <= 0 and not STATE_FILE.exists():
        raise ValueError("Set INITIAL_PURCHASE_VALUE to the total amount paid for your initial shares.")
    if initial_shares == 0 and initial_purchase_value != 0 and not STATE_FILE.exists():
        raise ValueError("INITIAL_PURCHASE_VALUE must be 0 when INITIAL_SHARES is 0.")
    if not api_key:
        raise RuntimeError("Missing TWELVE_DATA_API_KEY (GitHub secret API_KEY).")

    now = datetime.now(TZ)
    if market_hours_only and (now.weekday() >= 5 or not (time(9, 30) <= now.time() <= time(16, 0))):
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        skipped_report = {
            "ticker": ticker,
            "run_time": now.isoformat(),
            "status": "SKIPPED",
            "reason": "Outside regular US market hours.",
            "configured_initial_shares": initial_shares,
            "paper_trading_only": True,
        }
        (OUTPUT_DIR / "report.json").write_text(json.dumps(skipped_report, indent=2) + "\n", encoding="utf-8")
        REPORT_FILE.write_text(
            f"## {ticker} Paper-Trading Report\n\n"
            f"Skipped: outside regular US market hours.\n\n"
            f"Local time: {now.strftime('%Y-%m-%d %I:%M:%S %p %Z')}\n",
            encoding="utf-8",
        )
        print(REPORT_FILE.read_text())
        return

    market = get_market_data(ticker, api_key)
    state, initialized = load_or_initialize_state(
        ticker, market["price"], initial_shares, initial_purchase_value
    )
    signal, reason = choose_signal(market)
    if signal == "BUY" and float(state["cash"]) <= 0:
        signal = "HOLD"
        reason += " Existing cash balance is zero, so the simulator cannot fund an additional purchase."
    elif signal == "SELL" and float(state["shares"]) <= 0:
        signal = "HOLD"
        reason += " No shares are currently held, so there is nothing to sell."
    if initialized:
        print(f"Initialized paper portfolio with {initial_shares:g} shares of {ticker}.")
    state, trade = execute_paper_trade(state, signal, market["price"])
    save_state(state)
    write_report(ticker, market, signal, reason, trade, state)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        error_report = f"## Stock paper-trading run failed\n\n**Error:** `{exc}`\n"
        REPORT_FILE.write_text(error_report, encoding="utf-8")
        print(error_report, file=sys.stderr)
        raise
