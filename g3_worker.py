import os
import json
import datetime
import requests
import yfinance as yf
from zoneinfo import ZoneInfo

# ==============================================================================
# 1. G³ CANADA CONFIGURATION & RISK GOVERNANCE GUARDRAILS
# ==============================================================================
ROUTE_CURRENCY = os.getenv("G3_ROUTE_CURRENCY", "CAD")           # "CAD" (TSX/CDR) or "USD"
STARTING_CAPITAL = float(os.getenv("G3_STARTING_CAPITAL", "5000.0"))
STATE_FILE = "g3_paper_state.json"

# Phone Alert Webhooks
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
DISCORD_WEBHOOK = os.getenv("DISCORD_WEBHOOK_URL", "")

# G³ Six-Sleeve Target Weights (Canadian TSX/CDR vs US Route)
SLEEVE_CONFIG = {
    "CAD": {
        "VFV.TO": 0.250,   # Vanguard S&P 500 Index ETF (CAD)
        "NVDA.NE": 0.185,  # NVIDIA CDR (CAD-Hedged)
        "ZTL.NE": 0.180,   # BMO 20+ Yr US Treasury Bond ETF (CAD)
        "BRK.NE": 0.155,   # Berkshire Hathaway CDR (CAD-Hedged)
        "CGL.TO": 0.125,   # iShares Gold Bullion ETF (CAD-Hedged)
        "CBIL.TO": 0.105,  # Global X 0-3 Month T-Bill ETF (Min 10% Cash Floor)
    },
    "USD": {
        "SPY": 0.250,      # SPDR S&P 500 ETF
        "NVDA": 0.185,     # NVIDIA Corporation
        "TLT": 0.180,      # iShares 20+ Yr Treasury Bond ETF
        "BRK-B": 0.155,    # Berkshire Hathaway Class B
        "GLD": 0.125,      # SPDR Gold Shares
        "SGOV": 0.105,     # iShares 0-3 Month Treasury Bond ETF
    },
}

MAX_SLEEVE_CAP = 0.280       # Hard 28.0% ceiling per sleeve
MIN_DRIFT_TRIGGER = 0.015    # Only trade when drift >= 1.50%
KELLY_MULTIPLIER = 0.25      # 0.25x Quarter-Kelly dampening
FRICTION_BPS = 0.0004        # 4 bps realistic spread/routing drag


# ==============================================================================
# 2. PHONE NOTIFICATION HELPER (TELEGRAM & DISCORD)
# ==============================================================================
def send_phone_alert(title: str, body: str):
    message = f"*{title}*\n{body}"
    print(message)

    clean_token = TELEGRAM_TOKEN.strip().removeprefix("bot")
    clean_chat_id = TELEGRAM_CHAT_ID.strip()
    if clean_token and clean_chat_id:
        print(f"DEBUG_TOKEN: len={len(clean_token)}, start={clean_token[:6]}, end={clean_token[-4:]}")
        url = f"https://api.telegram.org/bot{clean_token}/sendMessage"
        resp = requests.post(
            url,
            json={"chat_id": clean_chat_id, "text": message},
            timeout=10,
        )
        print("TELEGRAM_STATUS:", resp.status_code, resp.text)
        
    if DISCORD_WEBHOOK:
        requests.post(
            DISCORD_WEBHOOK,
            json={"content": f"**{title}**\n{body}"},
            timeout=10,
        )


# ==============================================================================
# 3. LIVE PRICE TELEMETRY & CLOUD PAPER-LEDGER STATE
# ==============================================================================
def get_live_prices(tickers):
    prices = {}
    for sym in tickers:
        data = yf.Ticker(sym).history(period="5d", interval="15m")
        if not data.empty:
            prices[sym] = float(data["Close"].iloc[-1])
    return prices


def load_or_init_ledger(targets, prices):
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)

    shares = {}
    for sym, w in targets.items():
        px = prices[sym]
        shares[sym] = round((STARTING_CAPITAL * w) / px, 6)

    state = {
        "starting_capital": STARTING_CAPITAL,
        "last_close_nav": STARTING_CAPITAL,
        "shares": shares,
        "cash": 0.0,
        "trade_history": [],
    }
    save_ledger(state)
    return state


def save_ledger(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


# ==============================================================================
# 4. MAIN 30-MINUTE G³ STRATEGY SCAN & 4:00 PM ET (2:00 PM MST) CLOSE REPORT
# ==============================================================================
def run_g3_cycle():
    now_et = datetime.datetime.now(ZoneInfo("America/New_York"))
    now_mst = datetime.datetime.now(ZoneInfo("America/Edmonton"))
    is_close_window = (now_et.hour == 16 and now_et.minute < 30)

    targets = SLEEVE_CONFIG.get(ROUTE_CURRENCY, SLEEVE_CONFIG["CAD"])
    prices = get_live_prices(list(targets.keys()))
    state = load_or_init_ledger(targets, prices)

    sleeve_values = {sym: state["shares"].get(sym, 0.0) * prices[sym] for sym in targets}
    total_nav = sum(sleeve_values.values()) + state.get("cash", 0.0)
    last_close = state.get("last_close_nav", STARTING_CAPITAL)
    daily_pnl = total_nav - last_close
    daily_pct = (daily_pnl / last_close * 100) if last_close else 0.0
    total_pct = ((total_nav - STARTING_CAPITAL) / STARTING_CAPITAL) * 100

    executed_trades = []
    cash_sym = "CBIL.TO" if ROUTE_CURRENCY == "CAD" else "SGOV"

    for sym, target_w in targets.items():
        if sym == cash_sym:
            continue
        cur_val = sleeve_values[sym]
        cur_w = cur_val / total_nav if total_nav > 0 else 0.0
        capped_target = min(target_w, MAX_SLEEVE_CAP)
        drift = capped_target - cur_w

        if abs(drift) >= MIN_DRIFT_TRIGGER:
            kelly_step_w = drift * (KELLY_MULTIPLIER * 2.0)
            trade_dollars = abs(kelly_step_w) * total_nav
            if trade_dollars < 10.0:
                continue

            side = "BUY" if drift > 0 else "TRIM"
            px = prices[sym]
            fee = trade_dollars * FRICTION_BPS
            delta_shares = (trade_dollars - fee) / px

            if side == "BUY":
                state["shares"][sym] = round(state["shares"].get(sym, 0.0) + delta_shares, 6)
                state["shares"][cash_sym] = round(max(0.0, state["shares"].get(cash_sym, 0.0) - (trade_dollars / prices[cash_sym])), 6)
            else:
                state["shares"][sym] = round(max(0.0, state["shares"].get(sym, 0.0) - delta_shares), 6)
                state["shares"][cash_sym] = round(state["shares"].get(cash_sym, 0.0) + ((trade_dollars - fee) / prices[cash_sym]), 6)

            summary_line = (
                f"• *{side}* `{sym}` ${trade_dollars:.2f} {ROUTE_CURRENCY} @ `${px:.2f}` "
                f"(Weight {cur_w*100:.1f}% → {capped_target*100:.1f}%)"
            )
            executed_trades.append(summary_line)
            state["trade_history"].insert(0, {
                "timestamp_et": now_et.strftime("%Y-%m-%d %I:%M %p ET"),
                "timestamp_mst": now_mst.strftime("%Y-%m-%d %I:%M %p MST"),
                "side": side,
                "ticker": sym,
                "amount": round(trade_dollars, 2),
                "price": round(px, 2),
            })

    if executed_trades:
        send_phone_alert(
            f"G³ Trade Alert ({now_mst.strftime('%I:%M %p MST')} Edmonton / {now_et.strftime('%I:%M %p ET')})",
            "\n".join(executed_trades)
            + f"\n\nAccount NAV: `${total_nav:,.2f} {ROUTE_CURRENCY}` (`{daily_pct:+.2f}%` today | `{total_pct:+.2f}%` total)",
        )

    if is_close_window:
        state["last_close_nav"] = round(total_nav, 2)
        summary_lines = [
            f"📅 *Date:* {now_mst.strftime('%a, %b %d, %Y')} (4:00 PM ET / 2:00 PM MST Close)",
            f"💰 *Closing NAV:* `${total_nav:,.2f} {ROUTE_CURRENCY}` (`{daily_pct:+.2f}%` / `${daily_pnl:+.2f}` today)",
            f"📈 *Since Inception:* `{total_pct:+.2f}%` vs `${STARTING_CAPITAL:,.2f} {ROUTE_CURRENCY}` start",
            f"🧾 *Trades Executed in Close Cycle:* {len(executed_trades)}",
        ]
        send_phone_alert("G³ End-of-Market-Close Report", "\n".join(summary_lines))

    save_ledger(state)


if __name__ == "__main__":
       if os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch":
           send_phone_alert("G³ Bot Online ✅", "Manual test run connected to your Telegram!")
       run_g3_cycle()
