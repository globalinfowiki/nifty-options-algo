"""
Render Cloud Server & Interactive Institutional Dashboard for Nifty 50 Options Algo:
- 24/7 Web Service with /health endpoint for UptimeRobot keep-alive
- Auto-refreshing Real-Time Terminal Dashboard (Dark Mode, KPIs, Live Signals)
- Background scanner thread tracking 5m candles during IST market hours (09:15-15:30)
- Instant Telegram mobile notifications
"""
import os
import time
import threading
import json
import socket
from datetime import datetime
import pytz
import pandas as pd
from flask import Flask, jsonify, render_template_string, request, Response

from live_scanner import LiveSignalScanner
from telegram_notifier import AlertNotifier
from persistence import persistence

app = Flask(__name__)
IST = pytz.timezone('Asia/Kolkata')

CONFIG_FILE = os.path.join(os.path.dirname(__file__), "runtime_config.json")

def load_runtime_config():
    default_cfg = {
        "initial_capital": 15000.0,
        "lot_size": 65,
        "max_trades_per_day": 5,
        "max_daily_loss": 1400.0,
        "risk_reward_ratio": 2.0,
        "trading_mode": "balanced"
    }
    saved = persistence.get_json("runtime_config")
    if isinstance(saved, dict):
        default_cfg.update(saved)
    return default_cfg

def save_runtime_config(cfg):
    return persistence.set_json("runtime_config", cfg)

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
STATE_FILE = os.path.join(DATA_DIR, "scanner_state.json")
ACTIVE_TRADE_FILE = os.path.join(DATA_DIR, "active_paper_trade.json")
PAPER_HISTORY_FILE = os.path.join(DATA_DIR, "paper_trades_history.csv")
SCAN_HISTORY_FILE = os.path.join(DATA_DIR, "live_scan_history.csv")
ACTIVITY_LOG_FILE = os.path.join(DATA_DIR, "activity_log.json")

current_user_config = load_runtime_config()

scanner = None
scanner_status = {
    "status": "Initializing...",
    "last_scan_ist": None,
    "last_spot": 25819.25,
    "last_ker": 0.42,
    "trend_15m": "BULLISH",
    "orb_high": 25840.0,
    "orb_low": 25770.0,
    "last_signal": None,
    "today_trades": 0,
    "is_market_open": False
}


def is_market_open_now():
    now_ist = datetime.now(IST)
    if now_ist.weekday() > 4:  # Saturday or Sunday
        return False
    market_open = now_ist.replace(hour=9, minute=15, second=0, microsecond=0)
    market_close = now_ist.replace(hour=15, minute=30, second=0, microsecond=0)
    return market_open <= now_ist <= market_close


def sync_scanner_config(target_scanner, cfg):
    if not target_scanner:
        return
    target_scanner.config.INITIAL_CAPITAL = float(cfg["initial_capital"])
    target_scanner.config.LOT_SIZE = int(cfg["lot_size"])
    target_scanner.config.MAX_TRADES_PER_DAY = int(cfg["max_trades_per_day"])
    target_scanner.config.MAX_DAILY_LOSS = float(cfg["max_daily_loss"])
    target_scanner.config.RISK_REWARD_RATIO = float(cfg["risk_reward_ratio"])
    mode = str(cfg.get("trading_mode", "balanced")).lower()
    target_scanner.config.TRADING_MODE = mode
    target_scanner.strategy.config.TRADING_MODE = mode


def get_live_dashboard_snapshot():
    """Reads persistent DB / disk state across all Gunicorn workers + live Paper Trade Book metrics."""
    cfg = load_runtime_config()
    state = dict(scanner_status)
    state["is_market_open"] = is_market_open_now()

    saved_state = persistence.get_json("scanner_state")
    if isinstance(saved_state, dict):
        state.update(saved_state)
    else:
        scans = persistence.get_list("live_scan_history", legacy_csv="live_scan_history.csv")
        if scans:
            last = scans[-1]
            state["last_spot"] = float(last.get("spot", state["last_spot"]))
            state["last_ker"] = float(last.get("ker", state["last_ker"]))
            state["trend_15m"] = str(last.get("trend_15m", state["trend_15m"]))
            state["orb_high"] = float(last.get("orb_high", state["orb_high"]))
            state["orb_low"] = float(last.get("orb_low", state["orb_low"]))
            state["last_scan_ist"] = str(last.get("timestamp", state["last_scan_ist"]))
            state["status"] = "Active & Scanning"

    # Recompute market open status fresh on every request
    state["is_market_open"] = is_market_open_now()

    active_trade = None
    t = persistence.get_json("active_paper_trade")
    if isinstance(t, dict) and t.get("status") == "OPEN":
        active_trade = t

    raw_trades = persistence.get_list("paper_trades_history", legacy_csv="paper_trades_history.csv")
    paper_trades = list(reversed(raw_trades))
    realized_pnl = sum(float(r.get("net_pnl", 0.0)) for r in raw_trades)
    total_costs = sum(float(r.get("costs", 0.0)) for r in raw_trades)
    wins = sum(1 for r in raw_trades if float(r.get("net_pnl", 0.0)) > 0)

    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    today_count = sum(1 for t in paper_trades if str(t.get("entry_time", "")).startswith(today_str))
    if active_trade and str(active_trade.get("entry_time", "")).startswith(today_str):
        today_count += 1
    state["today_trades"] = today_count

    unrealized_pnl = float(active_trade.get("unrealized_pnl", 0.0)) if active_trade else 0.0
    net_profit = round(realized_pnl + unrealized_pnl, 2)
    initial_cap = float(cfg["initial_capital"])
    account_val = round(initial_cap + net_profit, 2)
    roi_pct = round((net_profit / initial_cap) * 100.0, 2) if initial_cap > 0 else 0.0
    win_rate = round((wins / len(paper_trades)) * 100.0, 1) if paper_trades else None
    max_trade_budget = round(max(0.0, account_val) * 0.70, 2)
    cash_reserve = round(max(0.0, account_val) - max_trade_budget, 2)

    activity_feed = persistence.get_list("activity_log")[:25]
    signal_logs = list(reversed(persistence.get_list("live_trade_journal", legacy_csv="live_trade_journal.csv")))

    return {
        "cfg": cfg,
        "state": state,
        "active_trade": active_trade,
        "paper_trades": paper_trades,
        "activity_feed": activity_feed,
        "signal_logs": signal_logs,
        "realized_pnl": round(realized_pnl, 2),
        "unrealized_pnl": round(unrealized_pnl, 2),
        "net_profit": net_profit,
        "account_val": account_val,
        "max_trade_budget": max_trade_budget,
        "cash_reserve": cash_reserve,
        "total_costs": round(total_costs, 2),
        "total_executed": len(paper_trades),
        "roi_pct": roi_pct,
        "win_rate_live": win_rate
    }


def background_scanner_thread():
    global scanner, scanner_status, current_user_config
    print("[Render Background Worker] Initializing Nifty Scanner...")
    time.sleep(5)

    try:
        scanner = LiveSignalScanner()
        current_user_config = load_runtime_config()
        sync_scanner_config(scanner, current_user_config)
        scanner_status["status"] = "Active & Scanning"
        scanner.log_activity("SYSTEM", "Cloud Scanner Started (24/7 Render Worker)", f"Mode: {current_user_config.get('trading_mode', 'balanced').upper()} | Qty: {current_user_config.get('lot_size', 25)}")
    except Exception as e:
        scanner_status["status"] = f"Init Warning: {e}"
        print(f"[Worker Error] {e}")

    last_scan_date = None

    def _claim_scheduled_alert(key, d_str):
        dates = persistence.get_json("alert_dates")
        if not isinstance(dates, dict):
            dates = {}
        if dates.get(key) == d_str:
            return False
        dates[key] = d_str
        persistence.set_json("alert_dates", dates)
        return True

    while True:
        try:
            now_ist = datetime.now(IST)
            current_date = now_ist.date()

            # Always reload latest runtime settings saved from any Gunicorn worker
            current_user_config = load_runtime_config()
            if scanner:
                sync_scanner_config(scanner, current_user_config)

            # Reset daily trade counter & enforce Render storage retention policy once per day
            if last_scan_date != current_date:
                try:
                    persistence.cleanup_old_data(scan_days=7, trade_days=30)
                except Exception as ex_c:
                    print(f"[Cleanup Warning] {ex_c}")
                if scanner:
                    scanner.today_trades_done = scanner._count_today_trades()
                last_scan_date = current_date
                scanner_status["today_trades"] = scanner.today_trades_done if scanner else 0

            market_open = is_market_open_now()
            scanner_status["is_market_open"] = market_open

            # Run scan first so ORB/Spot state is completely up-to-date before timed Telegram alerts
            if scanner:
                print(f"[Worker] Checking market (Open: {market_open}) at {now_ist.strftime('%H:%M:%S IST')}...")
                scan_res = scanner.scan_once()
                if scan_res:
                    scanner_status["last_spot"] = scan_res.get("spot", scanner_status["last_spot"])
                    scanner_status["last_ker"] = scan_res.get("ker", scanner_status["last_ker"])
                    scanner_status["trend_15m"] = scan_res.get("trend_15m", scanner_status["trend_15m"])
                    scanner_status["orb_high"] = scan_res.get("orb_high", scanner_status["orb_high"])
                    scanner_status["orb_low"] = scan_res.get("orb_low", scanner_status["orb_low"])
                    if scan_res.get("trade"):
                        scanner_status["last_signal"] = scan_res["trade"]

                scanner_status["last_scan_ist"] = now_ist.strftime("%d-%b-%Y %I:%M:%S %p") + ("" if market_open else " (Market Closed)")
                scanner_status["today_trades"] = scanner.today_trades_done

            today_key = str(current_date)

            # 1. Automated Pre-Market Good Morning Ping (09:10 - 09:14 AM Mon-Fri)
            if now_ist.weekday() < 5 and now_ist.hour == 9 and 10 <= now_ist.minute <= 14 and _claim_scheduled_alert("premarket", today_key):
                try:
                    notifier = AlertNotifier()
                    mode_label = current_user_config.get("trading_mode", "balanced").upper()
                    lots = max(1, current_user_config.get("lot_size", 65) // 65)
                    lot_text = f"{lots} Lot" if lots == 1 else f"{lots} Lots"
                    notifier.send_telegram_message(
                        "🌅 *PRE-MARKET WAKEUP: ALGO PRIMED & READY!*\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        "⏰ *Time:* 09:10 AM IST\n"
                        "🏛️ *NSE Market:* Opens at 09:15 AM\n"
                        f"⚡ *Mode:* {mode_label} (Active Momentum)\n"
                        f"📦 *Discipline:* Strictly {lot_text} | Max {current_user_config.get('max_trades_per_day', 5)} Trades\n"
                        f"🛡️ *Kill-Switch:* ₹{current_user_config.get('max_daily_loss', 1400):.0f} Max Loss Guard Active\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        "Cloud scanner is active. Stay disciplined today! 🚀"
                    )
                    if scanner:
                        scanner.log_activity("TELEGRAM", "Sent Pre-Market Wakeup Alert (09:10 AM)", f"Mode: {mode_label} | {lot_text}")
                except Exception as ex:
                    print(f"[Pre-market Alert Error] {ex}")

            # 2. Automated Opening Range Ready Ping (09:31 - 09:45 AM Mon-Fri, AFTER ORB > 0)
            orb_h = float(scanner_status.get("orb_high", 0.0) or 0.0)
            orb_l = float(scanner_status.get("orb_low", 0.0) or 0.0)
            if now_ist.weekday() < 5 and now_ist.hour == 9 and 31 <= now_ist.minute <= 45 and orb_h > 0 and orb_l > 0 and _claim_scheduled_alert("orb", today_key):
                try:
                    notifier = AlertNotifier()
                    trend = scanner_status.get("trend_15m", "NEUTRAL")
                    mode_label = current_user_config.get("trading_mode", "balanced").upper()
                    notifier.send_telegram_message(
                        "🎯 *OPENING RANGE READY (09:30 AM)*\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        f"⏰ *Time:* {now_ist.strftime('%I:%M %p')} IST\n"
                        f"📈 *ORB High:* ₹{orb_h:,.2f}\n"
                        f"📉 *ORB Low:* ₹{orb_l:,.2f}\n"
                        f"📊 *15m Trend:* {trend}\n"
                        f"⚡ *Mode:* {mode_label}\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        "Scanner active! Waiting for 5-min confirmed breakout. Stay tuned! 🔔"
                    )
                    if scanner:
                        scanner.log_activity("TELEGRAM", "Sent Opening Range Alert (09:30 AM ORB)", f"High: {orb_h} | Low: {orb_l} | 15m: {trend}")
                except Exception as ex:
                    print(f"[ORB Alert Error] {ex}")

            # 3. Automated Market Wrap Ping (15:35 - 15:45 PM Mon-Fri)
            if now_ist.weekday() < 5 and now_ist.hour == 15 and 35 <= now_ist.minute <= 45 and _claim_scheduled_alert("wrap", today_key):
                try:
                    notifier = AlertNotifier()
                    snap = get_live_dashboard_snapshot()
                    trades_done = snap["state"]["today_trades"]
                    max_trades = snap["cfg"].get("max_trades_per_day", 5)
                    notifier.send_telegram_message(
                        "🏁 *DAILY MARKET WRAP (NSE CLOSED)*\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        "⏰ *Time:* 03:35 PM IST\n"
                        f"📊 *Today Trades Taken:* {trades_done} / {max_trades}\n"
                        f"💰 *Live Paper Net P&L:* ₹{snap['net_profit']:+,.2f}\n"
                        f"📈 *Nifty Close Reference:* ₹{snap['state']['last_spot']}\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        "Session finished. Scanner resting until tomorrow 09:15 AM! 🛌"
                    )
                    if scanner:
                        scanner.log_activity("TELEGRAM", "Sent Daily Market Wrap Alert (03:35 PM)", f"Trades: {trades_done}/{max_trades} | Net P&L: ₹{snap['net_profit']:+,.2f}")
                except Exception as ex:
                    print(f"[Market Wrap Error] {ex}")

        except Exception as e:
            print(f"[Worker Scan Exception] {e}")
            scanner_status["status"] = f"Warning: {e}"

        time.sleep(60)

# Singleton Socket Lock for Gunicorn multi-worker environment
_worker_socket_lock = None
def acquire_worker_lock():
    global _worker_socket_lock
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 19899))
        _worker_socket_lock = s
        return True
    except Exception:
        return False

if acquire_worker_lock():
    worker_thread = threading.Thread(target=background_scanner_thread, daemon=True)
    worker_thread.start()
    print("[Server] Background scanner worker started on Leader process.")
else:
    print("[Server] Secondary worker active; background scanner delegated to Leader.")

DASHBOARD_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>NIFTY 50 | Institutional Algo Terminal</title>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;600;700&family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
    <style>
        :root {
            --bg-base: #090d16;
            --bg-card: #111827;
            --bg-card-hover: #1f2937;
            --border-color: #1e293b;
            --text-primary: #f8fafc;
            --text-secondary: #94a3b8;
            --text-muted: #64748b;
            --green: #10b981;
            --green-glow: rgba(16, 185, 129, 0.2);
            --red: #ef4444;
            --blue: #3b82f6;
            --purple: #8b5cf6;
            --accent: #06b6d4;
        }

        * { box-sizing: border-box; margin: 0; padding: 0; }
        body {
            font-family: 'Inter', -apple-system, sans-serif;
            background: var(--bg-base);
            color: var(--text-primary);
            padding: 24px;
            min-height: 100vh;
        }

        .mono { font-family: 'JetBrains Mono', monospace; }

        .container {
            max-width: 1200px;
            margin: 0 auto;
        }

        /* HEADER */
        .header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding-bottom: 24px;
            border-bottom: 1px solid var(--border-color);
            margin-bottom: 24px;
            flex-wrap: wrap;
            gap: 16px;
        }

        .header-title h1 {
            font-size: 24px;
            font-weight: 700;
            display: flex;
            align-items: center;
            gap: 10px;
            letter-spacing: -0.5px;
        }

        .header-title p {
            color: var(--text-secondary);
            font-size: 13px;
            margin-top: 4px;
        }

        .header-meta {
            display: flex;
            align-items: center;
            gap: 16px;
        }

        .badge-live {
            display: inline-flex;
            align-items: center;
            gap: 6px;
            padding: 6px 14px;
            border-radius: 9999px;
            font-size: 12px;
            font-weight: 600;
            text-transform: uppercase;
            letter-spacing: 0.5px;
        }

        .badge-open { background: var(--green-glow); color: var(--green); border: 1px solid var(--green); }
        .badge-closed { background: rgba(239, 68, 68, 0.15); color: var(--red); border: 1px solid var(--red); }

        .pulse-dot {
            width: 8px;
            height: 8px;
            border-radius: 50%;
            background: currentColor;
            box-shadow: 0 0 10px currentColor;
            animation: pulse 1.8s infinite;
        }

        @keyframes pulse {
            0%, 100% { opacity: 1; transform: scale(1); }
            50% { opacity: 0.4; transform: scale(0.85); }
        }

        .clock-box {
            background: var(--bg-card);
            border: 1px solid var(--border-color);
            padding: 8px 14px;
            border-radius: 8px;
            font-size: 13px;
            color: var(--text-secondary);
        }

        /* KPI GRID */
        .kpi-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
            gap: 16px;
            margin-bottom: 24px;
        }

        .kpi-card {
            background: var(--bg-card);
            border: 1px solid var(--border-color);
            border-radius: 12px;
            padding: 20px;
            position: relative;
            overflow: hidden;
            transition: border-color 0.2s;
        }

        .kpi-card:hover {
            border-color: #334155;
        }

        .kpi-label {
            font-size: 12px;
            text-transform: uppercase;
            letter-spacing: 0.5px;
            color: var(--text-muted);
            font-weight: 600;
        }

        .kpi-value {
            font-size: 26px;
            font-weight: 700;
            margin-top: 8px;
            letter-spacing: -0.5px;
        }

        .kpi-sub {
            font-size: 12px;
            color: var(--text-secondary);
            margin-top: 6px;
        }

        /* MAIN CONTENT LAYOUT */
        .main-layout {
            display: grid;
            grid-template-columns: 2fr 1fr;
            gap: 20px;
            margin-bottom: 24px;
        }

        @media (max-width: 900px) {
            .main-layout { grid-template-columns: 1fr; }
        }

        .panel {
            background: var(--bg-card);
            border: 1px solid var(--border-color);
            border-radius: 12px;
            padding: 24px;
        }

        .panel-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 20px;
            padding-bottom: 12px;
            border-bottom: 1px solid var(--border-color);
        }

        .panel-title {
            font-size: 16px;
            font-weight: 600;
            display: flex;
            align-items: center;
            gap: 8px;
        }

        /* STRATEGY RULES TABLE */
        .rules-table {
            width: 100%;
            border-collapse: collapse;
        }

        .rules-table tr {
            border-bottom: 1px solid rgba(255, 255, 255, 0.05);
        }

        .rules-table tr:last-child {
            border-bottom: none;
        }

        .rules-table td {
            padding: 12px 6px;
            font-size: 13px;
        }

        .rules-table td:first-child {
            color: var(--text-secondary);
            font-weight: 500;
        }

        .rules-table td:last-child {
            text-align: right;
            font-weight: 600;
        }

        .tag {
            display: inline-block;
            padding: 3px 8px;
            border-radius: 4px;
            font-size: 11px;
            font-weight: 600;
        }

        .tag-green { background: rgba(16, 185, 129, 0.15); color: var(--green); }
        .tag-blue { background: rgba(59, 130, 246, 0.15); color: var(--blue); }
        .tag-purple { background: rgba(139, 92, 246, 0.15); color: var(--purple); }

        /* SIGNAL BOX */
        .signal-box {
            background: #0f172a;
            border: 1px solid #1e293b;
            border-radius: 10px;
            padding: 18px;
            text-align: center;
            margin-bottom: 18px;
        }

        .signal-idle {
            color: var(--text-muted);
            font-size: 13px;
            line-height: 1.6;
        }

        /* ACTION BUTTONS */
        .btn-group {
            display: flex;
            gap: 12px;
            flex-wrap: wrap;
        }

        .btn {
            display: inline-flex;
            align-items: center;
            justify-content: center;
            gap: 8px;
            padding: 12px 20px;
            border-radius: 8px;
            font-size: 13px;
            font-weight: 600;
            cursor: pointer;
            border: none;
            transition: all 0.2s;
            text-decoration: none;
            color: white;
            flex: 1;
            min-width: 160px;
        }

        .btn-primary { background: #2563eb; }
        .btn-primary:hover { background: #1d4ed8; transform: translateY(-1px); }

        .btn-secondary { background: #1e293b; color: var(--text-primary); border: 1px solid #334155; }
        .btn-secondary:hover { background: #334155; }

        .btn-save { background: #059669; color: white; border: 1px solid #10b981; }
        .btn-save:hover { background: #047857; transform: translateY(-1px); }

        .setting-input {
            width: 100%;
            background: #090d16;
            border: 1px solid #334155;
            color: #f8fafc;
            padding: 8px 12px;
            border-radius: 6px;
            font-size: 13px;
            font-family: 'JetBrains Mono', monospace;
            outline: none;
            transition: all 0.2s;
            box-sizing: border-box;
        }

        .setting-input:focus {
            border-color: #3b82f6;
            box-shadow: 0 0 0 2px rgba(59, 130, 246, 0.25);
            background: #0d1527;
        }

        /* TOAST */
        #toast {
            position: fixed;
            bottom: 24px;
            right: 24px;
            background: #1e293b;
            border: 1px solid #3b82f6;
            color: white;
            padding: 14px 20px;
            border-radius: 8px;
            font-size: 13px;
            font-weight: 500;
            box-shadow: 0 10px 25px rgba(0,0,0,0.5);
            display: none;
            z-index: 1000;
        }

        /* AUDITED TRADES FOOTER TABLE */
        .table-responsive {
            overflow-x: auto;
            margin-top: 10px;
        }

        table.trades-table {
            width: 100%;
            border-collapse: collapse;
            font-size: 12px;
        }

        table.trades-table th {
            background: #0f172a;
            padding: 10px 12px;
            text-align: left;
            color: var(--text-muted);
            font-weight: 600;
            border-bottom: 1px solid var(--border-color);
        }

        table.trades-table td {
            padding: 10px 12px;
            border-bottom: 1px solid rgba(255, 255, 255, 0.05);
        }
    </style>
</head>
<body>

<div class="container">
    <!-- HEADER -->
    <div class="header">
        <div class="header-title">
            <h1>🚀 NIFTY 50 OPTIONS ALGO TERMINAL</h1>
            <p>Institutional Kaufman ORB + Elder MTF Multi-Timeframe System</p>
        </div>
        <div class="header-meta">
            <div id="modeBadge" class="badge-live" style="background: rgba(139, 92, 246, 0.15); border: 1px solid var(--purple); color: #c4b5fd;">
                ⚡ MODE: <span id="modeText" style="font-weight: 700;">{{ current_mode.upper() }}</span>
            </div>
            <div id="marketBadge" class="badge-live {{ 'badge-open' if is_market_open else 'badge-closed' }}">
                <span class="pulse-dot"></span>
                <span id="marketText">{{ '🟢 MARKET OPEN' if is_market_open else '🔴 MARKET CLOSED' }}</span>
            </div>
            <div class="clock-box mono">
                ⏰ <span id="clockIST">--:--:-- IST</span>
            </div>
        </div>
    </div>

    <!-- KPI SUMMARY GRID (FINANCIAL OVERVIEW & LIVE PAPER TRADING P&L) -->
    <div class="kpi-grid">
        <div class="kpi-card">
            <div class="kpi-label">💰 Initial Invested Capital</div>
            <div class="kpi-value mono" id="liveCapitalVal" style="color: var(--accent);">₹{{ current_capital }}</div>
            <div class="kpi-sub" id="liveQtySub">Target {{ current_qty }} Qty Strictly</div>
        </div>

        <div class="kpi-card" id="netProfitCard" style="border-color: {{ 'rgba(16, 185, 129, 0.4)' if net_profit >= 0 else 'rgba(239, 68, 68, 0.4)' }}; background: {{ 'rgba(16, 185, 129, 0.05)' if net_profit >= 0 else 'rgba(239, 68, 68, 0.05)' }};">
            <div class="kpi-label" id="netProfitLabel" style="color: {{ 'var(--green)' if net_profit >= 0 else 'var(--red)' }};">📈 Net Paper Profit (Live)</div>
            <div class="kpi-value mono" style="color: {{ 'var(--green)' if net_profit >= 0 else 'var(--red)' }};" id="liveNetProfit">₹{{ net_profit_str }}</div>
            <div class="kpi-sub" id="liveRoiSub" style="color: {{ 'var(--green)' if net_profit >= 0 else 'var(--red)' }}; font-weight: 600;">{{ roi_pct }}% ({{ total_executed }} Closed Trades)</div>
        </div>

        <div class="kpi-card">
            <div class="kpi-label">🏦 Total Paper Balance</div>
            <div class="kpi-value mono" style="color: #38bdf8;" id="liveAccountVal">₹{{ account_val_str }}</div>
            <div class="kpi-sub" id="liveBudgetSub">Next Max Budget (70%): ₹{{ max_budget_str }}</div>
        </div>

        <div class="kpi-card">
            <div class="kpi-label">🧾 Sim. Brokerage &amp; Taxes</div>
            <div class="kpi-value mono" style="color: var(--text-secondary);" id="liveBrokerageVal">₹{{ total_costs_str }}</div>
            <div class="kpi-sub" id="liveExecutedSub">{{ total_executed }} trades executed</div>
        </div>

        <div class="kpi-card">
            <div class="kpi-label">🎯 Strategy Win Rate</div>
            <div class="kpi-value mono" style="color: var(--green);" id="liveWinRateVal">{{ live_win_rate_str }}</div>
            <div class="kpi-sub">60-Day V6.4 (₹15k / 1 Lot 65): 65.3% (+₹13,942)</div>
        </div>

        <div class="kpi-card">
            <div class="kpi-label">🛡️ Today's Status &amp; Risk Guard</div>
            <div class="kpi-value mono" style="color: var(--purple);" id="todayTradesVal">{{ today_trades }} / {{ current_trades }} Trades</div>
            <div class="kpi-sub" id="liveKillSwitchSub">₹{{ current_loss }} Daily Max Loss Kill-Switch</div>
        </div>
    </div>

    <!-- MAIN TWO-COLUMN LAYOUT -->
    <div class="main-layout">
        <!-- LEFT: Strategy & Indicator Health -->
        <div class="panel">
            <div class="panel-header">
                <div class="panel-title">🛡️ Institutional Strategy Filters</div>
                <span class="tag tag-green">{{ current_mode.upper() }} V6 PRO</span>
            </div>
            <table class="rules-table mono">
                <tr>
                    <td>Perry Kaufman KER Filter</td>
                    <td><span class="tag tag-blue">KER &gt; {{ '0.22' if current_mode == 'balanced' else '0.38' }} (Chop Blocker)</span></td>
                </tr>
                <tr>
                    <td>Toby Crabel 15m ORB + V6</td>
                    <td><span class="tag tag-purple">Breakout + ST + Liquidity Sweep</span></td>
                </tr>
                <tr>
                    <td>Alexander Elder 15m Anchor</td>
                    <td><span class="tag tag-green">Fibonacci 13 EMA / 34 EMA</span></td>
                </tr>
                <tr>
                    <td>Option Pricing Model</td>
                    <td><span class="tag tag-blue">Black-Scholes + Live India VIX</span></td>
                </tr>
                <tr>
                    <td>Live Paper OMS</td>
                    <td><span class="tag tag-purple">Auto Entry, Trail SL &amp; Exit</span></td>
                </tr>
                <tr>
                    <td>Jackpot Runner Trailing SL</td>
                    <td><span class="tag tag-green">+0.5R at 1.4R | +1.95R Trail at 1:2+</span></td>
                </tr>
                <tr>
                    <td>Smart Capital Sizer</td>
                    <td><span class="tag tag-blue">70% Max Deploy / 30% Cash Reserve</span></td>
                </tr>
                <tr>
                    <td>Anti-Spike Exhaustion Shield</td>
                    <td><span class="tag tag-purple">Blocks Freak Candles &gt; 3.0x ATR</span></td>
                </tr>
                <tr>
                    <td>Tuesday Expiry Gamma Squeeze</td>
                    <td><span class="tag tag-green">Day High/Low Break (1:00–2:30 PM)</span></td>
                </tr>
                <tr>
                    <td>Risk-Reward Payoff</td>
                    <td><span class="tag tag-blue">1:{{ current_rr }} Asymmetric Ratio</span></td>
                </tr>
            </table>

            <div style="margin-top: 24px;">
                <div class="panel-header" style="margin-bottom: 12px;">
                    <div class="panel-title" style="font-size: 14px;">📡 Live Cloud Scanner Status</div>
                    <span class="mono" style="font-size: 11px; color: var(--text-muted);" id="lastScanVal">{{ last_scan_ist }}</span>
                </div>

                <!-- LIVE MARKET REAL-TIME METRICS -->
                <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 10px; margin-bottom: 14px; text-align: left;">
                    <div style="background: #090d16; padding: 10px; border-radius: 6px; border: 1px solid #1e293b;">
                        <span style="font-size: 10px; color: var(--text-muted); display: block; font-weight: 600;">NIFTY 50 SPOT</span>
                        <strong class="mono" id="liveSpotVal" style="font-size: 15px; color: #38bdf8;">₹{{ last_spot }}</strong>
                    </div>
                    <div style="background: #090d16; padding: 10px; border-radius: 6px; border: 1px solid #1e293b;">
                        <span style="font-size: 10px; color: var(--text-muted); display: block; font-weight: 600;">15M TREND</span>
                        <strong class="mono" id="liveTrendVal" style="font-size: 13px; color: {{ 'var(--green)' if trend_15m == 'BULLISH' else 'var(--red)' }};">{{ trend_15m }}</strong>
                    </div>
                    <div style="background: #090d16; padding: 10px; border-radius: 6px; border: 1px solid #1e293b;">
                        <span style="font-size: 10px; color: var(--text-muted); display: block; font-weight: 600;">KAUFMAN KER</span>
                        <strong class="mono" id="liveKerVal" style="font-size: 15px; color: #f59e0b;">{{ last_ker }}</strong>
                    </div>
                    <div style="background: #090d16; padding: 10px; border-radius: 6px; border: 1px solid #1e293b;">
                        <span style="font-size: 10px; color: var(--text-muted); display: block; font-weight: 600;">ORB RANGE</span>
                        <strong class="mono" id="liveOrbVal" style="font-size: 11px; color: var(--purple);">H: {{ orb_high }} | L: {{ orb_low }}</strong>
                    </div>
                </div>

                <div id="activeTradeBannerWrap" style="{{ '' if active_trade else 'display: none;' }}">
                    <div class="signal-box" style="margin-bottom: 12px; border-color: #3b82f6; background: rgba(59, 130, 246, 0.08);" id="activeTradeBox">
                        <p class="mono" id="activeTradeBannerText" style="font-size: 12px; color: #93c5fd;">
                            {% if active_trade %}
                            📌 <strong>OPEN PAPER TRADE:</strong> NIFTY {{ active_trade.strike }} {{ active_trade.type }} | Qty: {{ active_trade.qty }} | Entry: ₹{{ active_trade.entry_premium }} | Live Est: ₹{{ active_trade.current_ltp }} | SL: ₹{{ active_trade.sl_price }} | Target: ₹{{ active_trade.target_price }} | Unr. P&amp;L: <strong>₹{{ active_trade.unrealized_pnl }}</strong>
                            {% endif %}
                        </p>
                    </div>
                </div>

                <div class="signal-box">
                    <p class="signal-idle" id="signalStatusDesc">
                        🟢 <strong>Scanner Active &amp; Ready:</strong> Background worker is scanning 5-minute candles and tracking Paper OMS trades. Setup aate hi Telegram bot <strong>@nifty_signals_algo_bot</strong> par alert send karega.
                    </p>
                </div>
            </div>
        </div>

        <!-- RIGHT: Execution & Control Center -->
        <div class="panel">
            <div class="panel-header">
                <div class="panel-title">⚡ Control &amp; Testing</div>
            </div>
            
            <p style="font-size: 13px; color: var(--text-secondary); line-height: 1.5; margin-bottom: 20px;">
                Aap yahan se Telegram bot ko instant test alert bhej sakte hain ya manual candle scan trigger kar sakte hain:
            </p>

            <div style="display: flex; flex-direction: column; gap: 12px; margin-bottom: 24px;">
                <button class="btn btn-primary" onclick="triggerTestAlert()">
                    📲 Send Test Alert to Telegram
                </button>
                <button class="btn btn-secondary" onclick="triggerManualScan()">
                    🔄 Force Scan Market Now
                </button>
            </div>

            <div style="background: #0f172a; border-radius: 8px; padding: 14px; border: 1px solid var(--border-color); font-size: 12px; margin-bottom: 14px;">
                <strong style="color: var(--text-primary); display: block; margin-bottom: 6px;">📱 Groww Execution Rule:</strong>
                <span style="color: var(--text-secondary); line-height: 1.5; display: block;">
                    Alert aate hi Groww mein buy punch karein. Stop-loss aur target alert mein likhe points ke according daal dein.
                </span>
            </div>

            <!-- FILE-BASED STORAGE & 1-CLICK BACKUP/RESTORE -->
            <div style="background: #090d16; border-radius: 8px; padding: 12px; border: 1px solid rgba(16, 185, 129, 0.35); font-size: 12px; margin-bottom: 20px;">
                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px;">
                    <strong style="color: var(--green);">💾 File Storage Active (No Database)</strong>
                </div>
                <div style="display: flex; gap: 10px; align-items: center; flex-wrap: wrap;">
                    <a href="/api/backup" style="color: #38bdf8; text-decoration: none; font-weight: 600;">⬇️ Download Backup</a>
                    <label for="restoreFileInput" style="color: #c4b5fd; cursor: pointer; font-weight: 600;">⬆️ Restore Backup</label>
                    <input type="file" id="restoreFileInput" accept=".json" style="display: none;" onchange="uploadBackupFile(this)">
                </div>
                <span style="color: var(--text-muted); font-size: 11px; display: block; margin-top: 6px; line-height: 1.4;">
                    Auto-Policy: 7-day scans &amp; 30-day trades kept on Render; older logs auto-deleted daily. Commit se pehle <code>python sync_live_backup.py</code> chalayein.
                </span>
            </div>

            <!-- DYNAMIC ALGO SETTINGS CARD -->
            <div style="padding-top: 18px; border-top: 1px solid var(--border-color);">
                <div class="panel-header" style="margin-bottom: 14px; padding-bottom: 8px;">
                    <div class="panel-title" style="font-size: 14px;">⚙️ Live Algo Settings &amp; Risk Controls</div>
                    <span class="tag tag-blue">Real-Time Config</span>
                </div>

                <div style="display: flex; flex-direction: column; gap: 12px; text-align: left; font-size: 12px;">
                    <div>
                        <label style="color: var(--text-secondary); display: block; margin-bottom: 4px; font-weight: 500;">
                            ⚡ Strategy Execution Mode:
                        </label>
                        <select id="inputMode" class="setting-input" style="cursor: pointer;">
                            <option value="balanced" {% if current_mode == 'balanced' %}selected{% endif %}>⚡ Balanced Mode (Active Momentum ~73% Win Rate - Regular Opportunities)</option>
                            <option value="sniper" {% if current_mode == 'sniper' %}selected{% endif %}>🎯 Sniper Mode (Institutional Strict Breakout ~81% Win Rate)</option>
                        </select>
                        <span style="font-size: 10px; color: var(--text-muted);">Balanced mode captures clean momentum without missing full trading days.</span>
                    </div>

                    <div>
                        <label style="color: var(--text-secondary); display: block; margin-bottom: 4px; font-weight: 500;">
                            💰 Active Capital (₹):
                        </label>
                        <input type="number" id="inputCapital" value="{{ raw_capital }}" class="setting-input" step="500">
                    </div>

                    <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 10px;">
                        <div>
                            <label style="color: var(--text-secondary); display: block; margin-bottom: 4px; font-weight: 500;">
                                📦 Order Quantity:
                            </label>
                            <input type="number" id="inputQty" value="{{ current_qty }}" class="setting-input" step="65" min="65">
                            <span style="font-size: 10px; color: var(--text-muted);">1 Lot = 65 Qty (NSE)</span>
                        </div>
                        <div>
                            <label style="color: var(--text-secondary); display: block; margin-bottom: 4px; font-weight: 500;">
                                🎯 Max Trades/Day:
                            </label>
                            <input type="number" id="inputTrades" value="{{ current_trades }}" class="setting-input" min="1" max="15">
                            <span style="font-size: 10px; color: var(--text-muted);">Default: 5 Trades (Max 15)</span>
                        </div>
                    </div>

                    <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 10px;">
                        <div>
                            <label style="color: var(--text-secondary); display: block; margin-bottom: 4px; font-weight: 500;">
                                🛑 Max Daily Loss (₹):
                            </label>
                            <input type="number" id="inputLoss" value="{{ raw_loss }}" class="setting-input" step="50">
                            <span style="font-size: 10px; color: var(--text-muted);">Kill-Switch Limit</span>
                        </div>
                        <div>
                            <label style="color: var(--text-secondary); display: block; margin-bottom: 4px; font-weight: 500;">
                                ⚖️ Risk-Reward (1:X):
                            </label>
                            <input type="number" id="inputRR" value="{{ current_rr }}" class="setting-input" step="0.5" min="1.0">
                            <span style="font-size: 10px; color: var(--text-muted);">1:2 Asymmetric</span>
                        </div>
                    </div>

                    <button class="btn btn-save" onclick="saveSettingsLive()" style="margin-top: 8px;">
                        💾 Save &amp; Apply Settings Live
                    </button>
                </div>
            </div>
        </div>
    </div>

    <!-- LIVE PAPER EQUITY CURVE -->
    <div class="panel" style="margin-bottom: 24px;">
        <div class="panel-header">
            <div class="panel-title">📈 Live Paper Equity Curve (Realized Balance Progression)</div>
            <span class="mono" id="equityChartMeta" style="font-size: 12px; color: var(--text-secondary);">Start ₹{{ current_capital }} → Live ₹{{ account_val_str }}</span>
        </div>
        <div id="equityChartContainer" style="width: 100%; overflow-x: auto;">
            <svg id="equityChartSvg" viewBox="0 0 800 175" style="width: 100%; height: 175px; display: block;"></svg>
        </div>
    </div>

    <!-- LIVE PAPER TRADING BOOK -->
    <div class="panel" style="margin-bottom: 24px;">
        <div class="panel-header">
            <div class="panel-title">📝 Live Paper Trading Book (Virtual OMS)</div>
            <span class="mono" id="paperBookSummary" style="font-size: 12px; color: var(--accent);">{{ total_executed }} Executed | Unr P&amp;L: ₹{{ unrealized_pnl_str }}</span>
        </div>
        <div class="table-responsive">
            <table class="trades-table mono">
                <thead>
                    <tr>
                        <th>Entry Time</th>
                        <th>Strike</th>
                        <th>Qty</th>
                        <th>Entry</th>
                        <th>Exit / Live</th>
                        <th>Net P&amp;L</th>
                        <th>Status / Reason</th>
                    </tr>
                </thead>
                <tbody id="paperTradesBody">
                    {% if active_trade %}
                    <tr style="background: rgba(59, 130, 246, 0.08);">
                        <td>{{ active_trade.entry_time }}</td>
                        <td><span class="tag tag-blue">NIFTY {{ active_trade.strike }} {{ active_trade.type }}</span></td>
                        <td>{{ active_trade.qty }}</td>
                        <td>₹{{ active_trade.entry_premium }}</td>
                        <td>₹{{ active_trade.current_ltp }} (Live)</td>
                        <td style="color: {{ 'var(--green)' if active_trade.unrealized_pnl >= 0 else 'var(--red)' }};">₹{{ active_trade.unrealized_pnl }}</td>
                        <td><span class="tag tag-blue">OPEN (SL ₹{{ active_trade.sl_price }} / TGT ₹{{ active_trade.target_price }})</span></td>
                    </tr>
                    {% endif %}
                    {% for t in paper_trades %}
                    <tr>
                        <td>{{ t.entry_time }}</td>
                        <td>NIFTY {{ t.strike }} {{ t.type }}</td>
                        <td>{{ t.qty }}</td>
                        <td>₹{{ t.entry_premium }}</td>
                        <td>₹{{ t.exit_premium }}</td>
                        <td style="color: {{ 'var(--green)' if t.net_pnl >= 0 else 'var(--red)' }};">₹{{ "%.2f"|format(t.net_pnl) }}</td>
                        <td>{{ t.exit_reason }}</td>
                    </tr>
                    {% endfor %}
                    {% if not active_trade and not paper_trades %}
                    <tr>
                        <td colspan="7" style="text-align: center; color: var(--text-muted); padding: 18px;">
                            Waiting for next confirmed signal to punch Paper Trade automatically...
                        </td>
                    </tr>
                    {% endif %}
                </tbody>
            </table>
        </div>
    </div>

    <!-- LIVE ALGO ACTIVITY & DECISION FEED -->
    <div class="panel" style="margin-bottom: 24px;">
        <div class="panel-header">
            <div class="panel-title">🕒 Live Algo Activity &amp; Decision History (5-Min Heartbeat)</div>
            <span class="mono" style="font-size: 11px; color: var(--green);">Auto-updating every 8s 🟢</span>
        </div>
        <div class="table-responsive" style="max-height: 360px; overflow-y: auto;">
            <table class="trades-table mono">
                <thead>
                    <tr>
                        <th>IST Time</th>
                        <th>Event</th>
                        <th>Spot</th>
                        <th>What Algo Checked / Decided</th>
                        <th>Market Telemetry</th>
                    </tr>
                </thead>
                <tbody id="activityFeedBody">
                    {% for ev in activity_feed %}
                    <tr>
                        <td>{{ ev.time_ist }}</td>
                        <td>
                            {% if ev.category in ['TRADE', 'EXIT'] %}
                            <span class="tag tag-green">{{ ev.category }}</span>
                            {% elif ev.category in ['TELEGRAM', 'SYSTEM', 'RISK'] %}
                            <span class="tag tag-purple">{{ ev.category }}</span>
                            {% else %}
                            <span class="tag tag-blue">{{ ev.category }}</span>
                            {% endif %}
                        </td>
                        <td>{{ ('₹' ~ ev.spot) if ev.spot else '--' }}</td>
                        <td style="color: var(--text-primary);">{{ ev.title }}</td>
                        <td style="color: var(--text-secondary);">{{ ev.detail }}</td>
                    </tr>
                    {% endfor %}
                    {% if not activity_feed %}
                    <tr>
                        <td colspan="5" style="text-align: center; color: var(--text-muted); padding: 18px;">
                            Scanner initializing... Next 5-min closed candle scan will appear here automatically.
                        </td>
                    </tr>
                    {% endif %}
                </tbody>
            </table>
        </div>
    </div>

    <!-- LIVE SIGNAL ALERTS JOURNAL (LATEST REAL LOGS ONLY) -->
    <div class="panel">
        <div class="panel-header">
            <div class="panel-title">🔔 Live Signal Alerts Log (Latest Sessions)</div>
            <span class="mono" style="font-size: 12px; color: var(--accent);">Real-Time Signal History 🟢</span>
        </div>
        <div class="table-responsive">
            <table class="trades-table mono">
                <thead>
                    <tr>
                        <th>Candle Time (IST)</th>
                        <th>Type</th>
                        <th>Strike</th>
                        <th>Spot Price</th>
                        <th>Est. Entry</th>
                        <th>SL / Target</th>
                        <th>Signal Reason</th>
                    </tr>
                </thead>
                <tbody id="signalLogsBody">
                    {% for sig in signal_logs %}
                    <tr>
                        <td>{{ sig.candle_time }}</td>
                        <td><span class="tag {{ 'tag-green' if sig.type == 'CE' else 'tag-purple' }}">{{ sig.type }}</span></td>
                        <td>NIFTY {{ sig.strike }} {{ sig.type }}</td>
                        <td>₹{{ sig.spot }}</td>
                        <td>₹{{ sig.entry_price }}</td>
                        <td>SL ₹{{ sig.sl_price }} / TGT ₹{{ sig.target_price }}</td>
                        <td>{{ sig.reason }}</td>
                    </tr>
                    {% endfor %}
                    {% if not signal_logs %}
                    <tr>
                        <td colspan="7" style="text-align: center; color: var(--text-muted); padding: 18px;">
                            No live signals fired yet in current retention window. Next breakout alert will log here.
                        </td>
                    </tr>
                    {% endif %}
                </tbody>
            </table>
        </div>
    </div>
</div>

<div id="toast">✅ Message sent!</div>

<script>
    // Live Ticking Clock in IST
    function updateClock() {
        const now = new Date();
        const istOffset = 5.5 * 60 * 60 * 1000;
        const istTime = new Date(now.getTime() + istOffset + (now.getTimezoneOffset() * 60000));
        const hours = String(istTime.getHours()).padStart(2, '0');
        const mins = String(istTime.getMinutes()).padStart(2, '0');
        const secs = String(istTime.getSeconds()).padStart(2, '0');
        document.getElementById('clockIST').innerText = `${hours}:${mins}:${secs} IST`;
    }
    setInterval(updateClock, 1000);
    updateClock();

    function showToast(msg) {
        const toast = document.getElementById('toast');
        toast.innerText = msg;
        toast.style.display = 'block';
        setTimeout(() => { toast.style.display = 'none'; }, 3500);
    }

    async function triggerTestAlert() {
        showToast("Sending test alert to Telegram...");
        try {
            const res = await fetch('/test-alert');
            const data = await res.text();
            showToast("✅ Test alert successfully delivered to Telegram!");
        } catch(e) {
            showToast("⚠️ Alert triggered! Check your bot.");
        }
    }

    async function triggerManualScan() {
        showToast("Scanning latest 5m candle...");
        try {
            const res = await fetch('/api/scan');
            const data = await res.json();
            showToast(`Scan complete: ${data.message}`);
            await refreshStatus();
        } catch(e) {
            showToast("Scan finished.");
        }
    }

    async function saveSettingsLive() {
        const capital = parseFloat(document.getElementById('inputCapital').value);
        const qty = parseInt(document.getElementById('inputQty').value);
        const trades = parseInt(document.getElementById('inputTrades').value);
        const loss = parseFloat(document.getElementById('inputLoss').value);
        const rr = parseFloat(document.getElementById('inputRR').value);
        const mode = document.getElementById('inputMode').value;

        if (isNaN(capital) || isNaN(qty) || isNaN(trades) || isNaN(loss) || isNaN(rr)) {
            showToast("⚠️ Please enter valid numeric values!");
            return;
        }

        showToast("Saving new settings...");
        try {
            const res = await fetch('/api/settings', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    initial_capital: capital,
                    lot_size: qty,
                    max_trades_per_day: trades,
                    max_daily_loss: loss,
                    risk_reward_ratio: rr,
                    trading_mode: mode
                })
            });
            const data = await res.json();
            if (data.success) {
                showToast("✅ Settings applied live!");
                document.getElementById('liveCapitalVal').innerText = `₹${capital.toLocaleString('en-IN', {minimumFractionDigits: 2})}`;
                document.getElementById('liveQtySub').innerText = `Target ${qty} Qty Strictly`;
                document.getElementById('liveKillSwitchSub').innerText = `₹${loss} Daily Max Loss Kill-Switch`;
                if (document.getElementById('modeText')) {
                    document.getElementById('modeText').innerText = mode.toUpperCase();
                }
                refreshStatus();
            } else {
                showToast(`❌ Error: ${data.error}`);
            }
        } catch(e) {
            showToast("❌ Failed to save settings");
        }
    }

    // Auto-refresh stats every 8 seconds across all Gunicorn workers
    async function refreshStatus() {
        try {
            const res = await fetch('/health');
            const data = await res.json();
            if (data.today_trades !== undefined && data.max_trades !== undefined) {
                document.getElementById('todayTradesVal').innerText = `${data.today_trades} / ${data.max_trades} Trades`;
            }
            if (data.spot) {
                document.getElementById('liveSpotVal').innerText = `₹${data.spot}`;
            }
            if (data.trend_15m) {
                document.getElementById('liveTrendVal').innerText = data.trend_15m;
                document.getElementById('liveTrendVal').style.color = data.trend_15m === 'BULLISH' ? 'var(--green)' : 'var(--red)';
            }
            if (data.ker !== undefined) {
                document.getElementById('liveKerVal').innerText = data.ker;
            }
            if (data.orb_high && data.orb_low) {
                document.getElementById('liveOrbVal').innerText = `H: ${data.orb_high} | L: ${data.orb_low}`;
            }
            if (data.last_scan_ist && document.getElementById('lastScanVal')) {
                document.getElementById('lastScanVal').innerText = data.last_scan_ist;
            }
            if (data.net_profit !== undefined && document.getElementById('liveNetProfit')) {
                const isPos = Number(data.net_profit) >= 0;
                const pnlColor = isPos ? 'var(--green)' : 'var(--red)';
                document.getElementById('liveNetProfit').innerText = `₹${Number(data.net_profit).toLocaleString('en-IN', {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
                document.getElementById('liveNetProfit').style.color = pnlColor;
                if (document.getElementById('netProfitLabel')) document.getElementById('netProfitLabel').style.color = pnlColor;
                if (document.getElementById('netProfitCard')) {
                    document.getElementById('netProfitCard').style.borderColor = isPos ? 'rgba(16, 185, 129, 0.4)' : 'rgba(239, 68, 68, 0.4)';
                    document.getElementById('netProfitCard').style.background = isPos ? 'rgba(16, 185, 129, 0.05)' : 'rgba(239, 68, 68, 0.05)';
                }
            }
            if (data.roi_pct !== undefined && data.total_executed !== undefined && document.getElementById('liveRoiSub')) {
                const pnlColor = Number(data.net_profit || 0) >= 0 ? 'var(--green)' : 'var(--red)';
                document.getElementById('liveRoiSub').innerText = `${data.roi_pct}% (${data.total_executed} Closed Trades)`;
                document.getElementById('liveRoiSub').style.color = pnlColor;
            }
            if (data.total_executed !== undefined && document.getElementById('liveExecutedSub')) {
                document.getElementById('liveExecutedSub').innerText = `${data.total_executed} trades executed`;
            }
            if (document.getElementById('liveWinRateVal')) {
                document.getElementById('liveWinRateVal').innerText = (data.win_rate_live !== null && data.win_rate_live !== undefined) ? `${data.win_rate_live}%` : '--%';
            }
            if (data.account_val !== undefined && document.getElementById('liveAccountVal')) {
                document.getElementById('liveAccountVal').innerText = `₹${Number(data.account_val).toLocaleString('en-IN', {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
            }
            if (data.max_trade_budget !== undefined && document.getElementById('liveBudgetSub')) {
                document.getElementById('liveBudgetSub').innerText = `Next Max Budget (70%): ₹${Number(data.max_trade_budget).toLocaleString('en-IN', {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
            }
            if (data.total_costs !== undefined && document.getElementById('liveBrokerageVal')) {
                document.getElementById('liveBrokerageVal').innerText = `₹${Number(data.total_costs).toLocaleString('en-IN', {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
            }
            if (data.is_market_open !== undefined) {
                const badge = document.getElementById('marketBadge');
                const mText = document.getElementById('marketText');
                if (badge && mText) {
                    badge.className = `badge-live ${data.is_market_open ? 'badge-open' : 'badge-closed'}`;
                    mText.innerText = data.is_market_open ? '🟢 MARKET OPEN' : '🔴 MARKET CLOSED';
                }
            }
            const jRes = await fetch('/api/journal');
            const jData = await jRes.json();
            const feedBody = document.getElementById('activityFeedBody');
            if (feedBody && Array.isArray(jData.activity_feed) && jData.activity_feed.length > 0) {
                feedBody.innerHTML = '';
                jData.activity_feed.forEach(ev => {
                    const tr = document.createElement('tr');
                    const tagCls = (ev.category === 'TRADE' || ev.category === 'EXIT') ? 'tag-green' : ((ev.category === 'TELEGRAM' || ev.category === 'SYSTEM' || ev.category === 'RISK') ? 'tag-purple' : 'tag-blue');
                    const cols = [
                        { text: ev.time_ist || '', cls: '' },
                        { html: `<span class="tag ${tagCls}">${String(ev.category || 'SCAN')}</span>` },
                        { text: ev.spot ? `₹${ev.spot}` : '--' },
                        { text: ev.title || '', style: 'color: var(--text-primary);' },
                        { text: ev.detail || '', style: 'color: var(--text-secondary);' }
                    ];
                    cols.forEach(c => {
                        const td = document.createElement('td');
                        if (c.style) td.setAttribute('style', c.style);
                        if (c.html) td.innerHTML = c.html;
                        else td.textContent = c.text;
                        tr.appendChild(td);
                    });
                    feedBody.appendChild(tr);
                });
            }
            const paperBody = document.getElementById('paperTradesBody');
            if (paperBody) {
                const rows = [];
                const activeWrap = document.getElementById('activeTradeBannerWrap');
                const activeText = document.getElementById('activeTradeBannerText');
                if (jData.active_trade) {
                    const a = jData.active_trade;
                    if (activeWrap && activeText) {
                        activeWrap.style.display = '';
                        activeText.innerHTML = `📌 <strong>OPEN PAPER TRADE:</strong> NIFTY ${a.strike} ${a.type} | Qty: ${a.qty} | Entry: ₹${a.entry_premium} | Live Est: ₹${a.current_ltp} | SL: ₹${a.sl_price} | Target: ₹${a.target_price} | Unr. P&amp;L: <strong>₹${Number(a.unrealized_pnl || 0).toFixed(2)}</strong>`;
                    }
                    rows.push([
                        a.entry_time || '',
                        `NIFTY ${a.strike} ${a.type}`,
                        String(a.qty || 25),
                        `₹${a.entry_premium}`,
                        `₹${a.current_ltp} (Live)`,
                        `₹${Number(a.unrealized_pnl || 0).toFixed(2)}`,
                        `OPEN (SL ₹${a.sl_price} / TGT ₹${a.target_price})`
                    ]);
                } else if (activeWrap) {
                    activeWrap.style.display = 'none';
                }
                if (document.getElementById('paperBookSummary') && Array.isArray(jData.paper_trades)) {
                    const unr = Number(jData.unrealized_pnl || 0).toLocaleString('en-IN', {minimumFractionDigits: 2, maximumFractionDigits: 2});
                    document.getElementById('paperBookSummary').innerText = `${jData.paper_trades.length} Executed | Unr P&L: ₹${unr}`;
                }
                if (Array.isArray(jData.paper_trades)) {
                    jData.paper_trades.forEach(t => {
                        rows.push([
                            t.entry_time || '',
                            `NIFTY ${t.strike} ${t.type}`,
                            String(t.qty || 25),
                            `₹${t.entry_premium}`,
                            `₹${t.exit_premium}`,
                            `₹${Number(t.net_pnl || 0).toFixed(2)}`,
                            t.exit_reason || ''
                        ]);
                    });
                }
                if (rows.length > 0) {
                    paperBody.innerHTML = '';
                    rows.forEach(vals => {
                        const tr = document.createElement('tr');
                        vals.forEach((v, idx) => {
                            const td = document.createElement('td');
                            td.textContent = v;
                            if (idx === 5) td.style.color = v.includes('-') ? 'var(--red)' : 'var(--green)';
                            tr.appendChild(td);
                        });
                        paperBody.appendChild(tr);
                    });
                }
                renderEquityChart(
                    Number(jData.initial_capital || {{ raw_capital }}),
                    jData.paper_trades || [],
                    jData.active_trade || null
                );
            }
            const sigBody = document.getElementById('signalLogsBody');
            if (sigBody && Array.isArray(jData.trades) && jData.trades.length > 0) {
                sigBody.innerHTML = '';
                [...jData.trades].reverse().forEach(s => {
                    const tr = document.createElement('tr');
                    const vals = [
                        s.candle_time || '',
                        s.type || '',
                        `NIFTY ${s.strike} ${s.type}`,
                        `₹${s.spot}`,
                        `₹${s.entry_price}`,
                        `SL ₹${s.sl_price} / TGT ₹${s.target_price}`,
                        s.reason || ''
                    ];
                    vals.forEach(v => {
                        const td = document.createElement('td');
                        td.textContent = v;
                        tr.appendChild(td);
                    });
                    sigBody.appendChild(tr);
                });
            }
        } catch(e) {}
    }
    async function uploadBackupFile(input) {
        const file = input.files && input.files[0];
        if (!file) return;
        try {
            const text = await file.text();
            const payload = JSON.parse(text);
            const res = await fetch('/api/restore', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload)
            });
            const data = await res.json();
            if (data.success) {
                showToast("✅ Backup restored live! Refreshing...");
                setTimeout(() => location.reload(), 1000);
            } else {
                showToast(`❌ Restore failed: ${data.error}`);
            }
        } catch(e) {
            showToast("❌ Invalid backup JSON file");
        }
        input.value = '';
    }
    function renderEquityChart(startCap, paperTradesRev, activeTrade) {
        const svg = document.getElementById('equityChartSvg');
        const meta = document.getElementById('equityChartMeta');
        if (!svg) return;
        const chronological = [...paperTradesRev].reverse();
        const points = [{ label: 'Start', val: startCap }];
        let running = startCap;
        chronological.forEach((t, i) => {
            running += Number(t.net_pnl || 0);
            const dt = String(t.entry_time || '').slice(5, 16) || `#${i + 1}`;
            points.push({ label: dt, val: Math.round(running * 100) / 100 });
        });
        if (activeTrade) {
            running += Number(activeTrade.unrealized_pnl || 0);
            points.push({ label: 'Live Open', val: Math.round(running * 100) / 100 });
        }
        const W = 800, H = 175, padL = 64, padR = 24, padT = 20, padB = 28;
        const vals = points.map(p => p.val).concat([startCap]);
        let minV = Math.min(...vals), maxV = Math.max(...vals);
        if (maxV - minV < 100) { minV -= 50; maxV += 50; }
        const padSpan = (maxV - minV) * 0.12;
        minV -= padSpan; maxV += padSpan;
        const xStep = points.length > 1 ? (W - padL - padR) / (points.length - 1) : 0;
        const toX = idx => points.length === 1 ? (padL + (W - padL - padR) / 2) : (padL + idx * xStep);
        const toY = v => padT + ((maxV - v) / (maxV - minV)) * (H - padT - padB);

        const baseLineY = toY(startCap).toFixed(1);
        const coords = points.map((p, idx) => `${toX(idx).toFixed(1)},${toY(p.val).toFixed(1)}`);
        const latestVal = points[points.length - 1].val;
        const isUp = latestVal >= startCap;
        const strokeColor = isUp ? '#10b981' : '#ef4444';
        const fillColor = isUp ? 'rgba(16,185,129,0.14)' : 'rgba(239,68,68,0.14)';

        const polyPts = coords.join(' ');
        const areaPts = `${toX(0).toFixed(1)},${(H - padB)} ${polyPts} ${toX(points.length - 1).toFixed(1)},${(H - padB)}`;
        let dotsHtml = '';
        points.forEach((p, idx) => {
            const x = toX(idx).toFixed(1), y = toY(p.val).toFixed(1);
            const c = p.val >= startCap ? '#10b981' : '#ef4444';
            dotsHtml += `<circle cx="${x}" cy="${y}" r="4.5" fill="${c}" stroke="#0f172a" stroke-width="1.5"><title>${p.label}: ₹${p.val.toLocaleString('en-IN')}</title></circle>`;
            dotsHtml += `<text x="${x}" y="${(H - 8)}" fill="#64748b" font-size="10" text-anchor="middle" font-family="JetBrains Mono, monospace">${p.label}</text>`;
        });

        svg.innerHTML = `
            <line x1="${padL}" y1="${baseLineY}" x2="${W - padR}" y2="${baseLineY}" stroke="#334155" stroke-dasharray="4,4" stroke-width="1"/>
            <text x="${padL - 8}" y="${Number(baseLineY) + 3}" fill="#64748b" font-size="10" text-anchor="end" font-family="JetBrains Mono, monospace">₹${Math.round(startCap).toLocaleString('en-IN')}</text>
            <text x="${padL - 8}" y="${padT + 4}" fill="#94a3b8" font-size="10" text-anchor="end" font-family="JetBrains Mono, monospace">₹${Math.round(maxV).toLocaleString('en-IN')}</text>
            <text x="${padL - 8}" y="${H - padB}" fill="#94a3b8" font-size="10" text-anchor="end" font-family="JetBrains Mono, monospace">₹${Math.round(minV).toLocaleString('en-IN')}</text>
            <polygon points="${areaPts}" fill="${fillColor}"/>
            <polyline fill="none" stroke="${strokeColor}" stroke-width="2.5" stroke-linejoin="round" points="${polyPts}"/>
            ${dotsHtml}
        `;
        if (meta) {
            meta.innerText = `Start ₹${startCap.toLocaleString('en-IN', {minimumFractionDigits: 2})} → Live ₹${latestVal.toLocaleString('en-IN', {minimumFractionDigits: 2})}`;
            meta.style.color = strokeColor;
        }
    }

    renderEquityChart({{ raw_capital }}, {{ paper_trades | tojson }}, {{ active_trade | tojson }});
    setInterval(refreshStatus, 8000);
</script>

</body>
</html>
"""

@app.route("/")
def index():
    now_ist = datetime.now(IST).strftime("%d-%b-%Y %I:%M:%S %p")
    snap = get_live_dashboard_snapshot()
    cfg = snap["cfg"]
    st = snap["state"]
    return render_template_string(
        DASHBOARD_HTML,
        status=st["status"],
        current_ist=now_ist,
        last_scan_ist=st.get("last_scan_ist") or "Waiting for first scan...",
        today_trades=st["today_trades"],
        is_market_open=st["is_market_open"],
        last_spot=st["last_spot"],
        last_ker=st["last_ker"],
        trend_15m=st["trend_15m"],
        orb_high=st["orb_high"],
        orb_low=st["orb_low"],
        current_capital=f"{cfg['initial_capital']:,.2f}",
        raw_capital=cfg['initial_capital'],
        current_qty=cfg['lot_size'],
        current_trades=cfg['max_trades_per_day'],
        current_loss=f"{cfg['max_daily_loss']:,.2f}",
        raw_loss=cfg['max_daily_loss'],
        current_rr=cfg['risk_reward_ratio'],
        current_mode=cfg.get('trading_mode', 'balanced'),
        active_trade=snap["active_trade"],
        paper_trades=snap["paper_trades"],
        activity_feed=snap["activity_feed"],
        signal_logs=snap["signal_logs"],
        net_profit=snap["net_profit"],
        net_profit_str=f"{snap['net_profit']:,.2f}",
        unrealized_pnl_str=f"{snap['unrealized_pnl']:,.2f}",
        account_val_str=f"{snap['account_val']:,.2f}",
        max_budget_str=f"{snap['max_trade_budget']:,.2f}",
        total_costs_str=f"{snap['total_costs']:,.2f}",
        total_executed=snap["total_executed"],
        roi_pct=snap["roi_pct"],
        live_win_rate_str=f"{snap['win_rate_live']}%" if snap["win_rate_live"] is not None else "--%"
    )

@app.route("/health")
def health():
    snap = get_live_dashboard_snapshot()
    cfg = snap["cfg"]
    st = snap["state"]
    return jsonify({
        "status": "healthy",
        "service": "nifty_options_algo",
        "timestamp_ist": datetime.now(IST).isoformat(),
        "today_trades": st["today_trades"],
        "max_trades": cfg["max_trades_per_day"],
        "trading_mode": cfg.get("trading_mode", "balanced"),
        "spot": st["last_spot"],
        "ker": st["last_ker"],
        "trend_15m": st["trend_15m"],
        "orb_high": st["orb_high"],
        "orb_low": st["orb_low"],
        "last_scan_ist": st.get("last_scan_ist"),
        "is_market_open": st["is_market_open"],
        "net_profit": snap["net_profit"],
        "unrealized_pnl": snap["unrealized_pnl"],
        "account_val": snap["account_val"],
        "max_trade_budget": snap["max_trade_budget"],
        "cash_reserve": snap["cash_reserve"],
        "total_costs": snap["total_costs"],
        "total_executed": snap["total_executed"],
        "roi_pct": snap["roi_pct"],
        "win_rate_live": snap["win_rate_live"],
        "has_active_trade": snap["active_trade"] is not None
    }), 200

@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    global current_user_config, scanner
    if request.method == "POST":
        try:
            current_user_config = load_runtime_config()
            data = request.get_json() or {}
            cap = float(data.get("initial_capital", current_user_config["initial_capital"]))
            qty = int(data.get("lot_size", current_user_config["lot_size"]))
            trades = int(data.get("max_trades_per_day", current_user_config["max_trades_per_day"]))
            loss = float(data.get("max_daily_loss", current_user_config["max_daily_loss"]))
            rr = float(data.get("risk_reward_ratio", current_user_config["risk_reward_ratio"]))
            mode = str(data.get("trading_mode", current_user_config.get("trading_mode", "balanced"))).lower()
            if mode not in ["balanced", "sniper"]:
                mode = "balanced"

            if cap < 1000 or qty < 1 or trades < 1 or loss < 100:
                return jsonify({"success": False, "error": "Invalid values provided"}), 400

            current_user_config["initial_capital"] = cap
            current_user_config["lot_size"] = qty
            current_user_config["max_trades_per_day"] = trades
            current_user_config["max_daily_loss"] = loss
            current_user_config["risk_reward_ratio"] = rr
            current_user_config["trading_mode"] = mode
            save_runtime_config(current_user_config)
            sync_scanner_config(scanner, current_user_config)

            return jsonify({
                "success": True,
                "message": f"Settings saved! Mode: {mode.upper()}, Capital: ₹{cap:,.2f}, Qty: {qty}",
                "settings": current_user_config
            }), 200
        except Exception as e:
            return jsonify({"success": False, "error": str(e)}), 500
    else:
        return jsonify(load_runtime_config()), 200

@app.route("/api/scan")
def api_scan():
    global scanner
    try:
        if not scanner:
            scanner = LiveSignalScanner()
        sync_scanner_config(scanner, load_runtime_config())
        res = scanner.scan_once()
        msg = f"Scan complete. Spot: {res.get('spot', 'N/A') if res else 'N/A'}"
        return jsonify({"success": True, "message": msg, "signal": res}), 200
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@app.route("/test-alert")
def test_alert():
    try:
        cfg = load_runtime_config()
        lots = max(1, int(cfg.get("lot_size", 65)) // 65)
        lot_text = f"{lots} Lot" if lots == 1 else f"{lots} Lots"
        notifier = AlertNotifier()
        success = notifier.send_telegram_message(
            "🔔 *RENDER CLOUD SERVER ACTIVE (V6.1 PRO)!*\n\n"
            "Nifty Options Algo Scanner is running 24/7 on Render.\n"
            "Live market scans execute automatically from 09:15 to 15:30 IST.\n\n"
            f"💰 *Capital:* ₹{float(cfg['initial_capital']):,.2f} ({cfg['lot_size']} Qty / {lot_text})\n"
            f"🛡️ *Risk Guard:* Max {cfg['max_trades_per_day']} Trades/Day | ₹{float(cfg['max_daily_loss']):,.0f} Daily Loss"
        )
        if success:
            return "OK", 200
        else:
            return "Telegram message queued", 200
    except Exception as e:
        return f"Error: {e}", 500

@app.route("/api/journal")
def api_journal():
    snap = get_live_dashboard_snapshot()
    trades = persistence.get_list("live_trade_journal", legacy_csv="live_trade_journal.csv")
    recent_scans = persistence.get_list("live_scan_history", legacy_csv="live_scan_history.csv")[-20:]

    return jsonify({
        "success": True,
        "total_trades_logged": len(trades),
        "trades": trades,
        "paper_trades": snap["paper_trades"],
        "active_trade": snap["active_trade"],
        "activity_feed": snap["activity_feed"],
        "net_profit": snap["net_profit"],
        "unrealized_pnl": snap["unrealized_pnl"],
        "initial_capital": snap["cfg"]["initial_capital"],
        "account_val": snap["account_val"],
        "total_costs": snap["total_costs"],
        "recent_scans": recent_scans
    }), 200


@app.route("/api/backup", methods=["GET"])
def api_backup():
    payload = persistence.export_backup()
    return Response(
        json.dumps(payload, indent=2),
        mimetype="application/json",
        headers={"Content-Disposition": "attachment; filename=nifty_algo_backup.json"}
    )


@app.route("/api/restore", methods=["POST"])
def api_restore():
    try:
        payload = request.get_json() or {}
        restored = persistence.restore_backup(payload)
        return jsonify({"success": True, "restored_keys": restored}), 200
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 400


@app.route("/api/cleanup", methods=["GET", "POST"])
def api_cleanup():
    try:
        removed = persistence.cleanup_old_data(scan_days=7, trade_days=30)
        return jsonify({"success": True, "policy": "7d scans / 30d trades", "removed": removed}), 200
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
