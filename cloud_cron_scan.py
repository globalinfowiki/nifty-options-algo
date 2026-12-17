"""
Serverless Cloud Cron Runner (GitHub Actions):
Executes every 5 minutes during NSE Market Hours (Mon-Fri 09:10 - 15:45 IST),
runs LiveSignalScanner + Paper OMS + Scheduled Telegram Alerts, and persists
updated state cleanly into `data/*.json`.
"""
from datetime import datetime, time as dtime
import pytz

from live_scanner import LiveSignalScanner
from persistence import persistence

IST = pytz.timezone("Asia/Kolkata")


def load_and_sync_config(scanner):
    cfg = {
        "initial_capital": 15000.0,
        "lot_size": 65,
        "max_trades_per_day": 5,
        "max_daily_loss": 1400.0,
        "risk_reward_ratio": 2.0,
        "trading_mode": "balanced",
    }
    saved = persistence.get_json("runtime_config")
    if isinstance(saved, dict):
        cfg.update(saved)

    scanner.config.INITIAL_CAPITAL = float(cfg["initial_capital"])
    scanner.config.LOT_SIZE = int(cfg["lot_size"])
    scanner.config.MAX_TRADES_PER_DAY = int(cfg["max_trades_per_day"])
    scanner.config.MAX_DAILY_LOSS = float(cfg["max_daily_loss"])
    scanner.config.RISK_REWARD_RATIO = float(cfg["risk_reward_ratio"])
    mode = str(cfg.get("trading_mode", "balanced")).lower()
    scanner.config.TRADING_MODE = mode
    scanner.strategy.config.TRADING_MODE = mode
    return cfg


def run_cron_cycle(now_ist=None, force_scan=False):
    now_ist = now_ist or datetime.now(IST)
    if now_ist.weekday() >= 5 and not force_scan:
        print(f"[Cron] Weekend ({now_ist.strftime('%A')}) — market closed.")
        return {"skipped": "weekend"}

    tod = now_ist.time()
    if not force_scan and not (dtime(9, 5) <= tod <= dtime(15, 50)):
        print(f"[Cron] Outside IST market window ({now_ist.strftime('%H:%M IST')}).")
        return {"skipped": "outside_hours"}

    scanner = LiveSignalScanner()
    cfg = load_and_sync_config(scanner)
    today_key = now_ist.strftime("%Y-%m-%d")

    # Daily storage retention cleanup (once per day)
    if scanner._claim_daily_alert("cleanup", today_key):
        persistence.cleanup_old_data(scan_days=7, trade_days=30)

    # 1. Pre-Market Wakeup Alert (09:10 - 09:14 IST)
    if dtime(9, 10) <= tod <= dtime(9, 14) and scanner._claim_daily_alert("premarket", today_key):
        mode_label = cfg.get("trading_mode", "balanced").upper()
        lots = max(1, int(cfg.get("lot_size", 65)) // 65)
        lot_text = f"{lots} Lot" if lots == 1 else f"{lots} Lots"
        scanner.notifier.send_telegram_message(
            "🌅 *PRE-MARKET WAKEUP: CLOUD ALGO READY!*\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "⏰ *Time:* 09:10 AM IST (GitHub Cloud)\n"
            "🏛️ *NSE Market:* Opens at 09:15 AM\n"
            f"⚡ *Mode:* {mode_label} V6.3\n"
            f"📦 *Discipline:* {cfg['lot_size']} Qty ({lot_text}) | Max {cfg['max_trades_per_day']} Trades\n"
            f"🛡️ *Kill-Switch:* ₹{float(cfg['max_daily_loss']):,.0f} Max Loss Guard\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Free Cloud Cron active. Stay disciplined today! 🚀"
        )
        scanner.log_activity("TELEGRAM", "Sent Pre-Market Wakeup Alert (09:10 AM)", f"Mode: {mode_label} | {lot_text}")

    # 2. Run Market Scan during NSE session (09:15 - 15:35 IST) or when forced
    scan_res = None
    if force_scan or (dtime(9, 15) <= tod <= dtime(15, 35)):
        scan_res = scanner.scan_once()

    # 3. Opening Range Ready Alert (09:31 - 09:45 IST, after ORB > 0)
    orb_h = float(scan_res.get("orb_high", 0.0) or 0.0) if scan_res else 0.0
    orb_l = float(scan_res.get("orb_low", 0.0) or 0.0) if scan_res else 0.0
    if dtime(9, 31) <= tod <= dtime(9, 45) and orb_h > 0 and orb_l > 0 and scanner._claim_daily_alert("orb", today_key):
        trend = scan_res.get("trend_15m", "NEUTRAL")
        mode_label = cfg.get("trading_mode", "balanced").upper()
        scanner.notifier.send_telegram_message(
            "🎯 *OPENING RANGE READY (09:30 AM)*\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"⏰ *Time:* {now_ist.strftime('%I:%M %p')} IST\n"
            f"📈 *ORB High:* ₹{orb_h:,.2f}\n"
            f"📉 *ORB Low:* ₹{orb_l:,.2f}\n"
            f"📊 *15m Trend:* {trend}\n"
            f"⚡ *Mode:* {mode_label}\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Cloud scanner active! Waiting for confirmed breakout. 🔔"
        )
        scanner.log_activity("TELEGRAM", "Sent Opening Range Alert (09:30 AM ORB)", f"High: {orb_h} | Low: {orb_l} | 15m: {trend}")

    # 4. Daily Market Wrap Alert (15:35 - 15:45 IST)
    if dtime(15, 35) <= tod <= dtime(15, 45) and scanner._claim_daily_alert("wrap", today_key):
        trades_done = scanner._count_today_trades()
        records = persistence.get_list("paper_trades_history", legacy_csv="paper_trades_history.csv")
        net_profit = round(sum(float(r.get("net_pnl", 0.0)) for r in records), 2)
        last_spot = scan_res.get("spot") if scan_res else (persistence.get_json("scanner_state") or {}).get("last_spot", "--")
        scanner.notifier.send_telegram_message(
            "🏁 *DAILY MARKET WRAP (NSE CLOSED)*\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "⏰ *Time:* 03:35 PM IST\n"
            f"📊 *Today Trades Taken:* {trades_done} / {cfg['max_trades_per_day']}\n"
            f"💰 *Live Paper Net P&L:* ₹{net_profit:+,.2f}\n"
            f"📈 *Nifty Close Reference:* ₹{last_spot}\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Session finished. Cloud scanner resting until tomorrow! 🛌"
        )
        scanner.log_activity("TELEGRAM", "Sent Daily Market Wrap Alert (03:35 PM)", f"Trades: {trades_done}/{cfg['max_trades_per_day']} | Net P&L: ₹{net_profit:+,.2f}")

    return {"scan": scan_res, "today_trades": scanner.today_trades_done}


if __name__ == "__main__":
    run_cron_cycle()
