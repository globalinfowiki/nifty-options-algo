"""
Notification Engine:
1. Audio Alert (Beep sound on PC so you don't miss trades)
2. Beautiful Console Box
3. Telegram Bot Notification (Automated when on personal Wi-Fi / Hotspot)
"""
import requests
import json
import time
import pytz
try:
    import winsound
except ImportError:
    winsound = None
from datetime import datetime

IST = pytz.timezone("Asia/Kolkata")

class AlertNotifier:
    def __init__(self, bot_token="9148002055:AAHp3ZmZR2uvwdyF_ri3jxJdpNc-5fCDHqc", chat_id="7827646925"):
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.telegram_active = bool(bot_token and chat_id)

    def play_sound(self, alert_type="entry"):
        if not winsound:
            return
        try:
            if alert_type == "entry":
                # Double beep for entry
                winsound.Beep(1200, 200)
                winsound.Beep(1600, 300)
            else:
                # Single long beep for exit
                winsound.Beep(1000, 400)
        except Exception:
            pass

    def send_telegram_message(self, message: str, max_retries=3):
        if not self.telegram_active:
            return False
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": message,
            "parse_mode": "Markdown"
        }
        for attempt in range(max_retries):
            try:
                res = requests.post(url, json=payload, timeout=8)
                if res.status_code == 200:
                    return True
                # Fallback to plain text if Markdown entity parsing fails on special characters
                if res.status_code == 400 and "parse_mode" in payload:
                    print(f"[Telegram Warning] Markdown parse error (400), retrying plain text...")
                    payload = {"chat_id": self.chat_id, "text": message.replace("*", "").replace("`", "")}
                    res2 = requests.post(url, json=payload, timeout=8)
                    if res2.status_code == 200:
                        return True
                print(f"[Telegram Error] Attempt {attempt + 1}/{max_retries} HTTP {res.status_code}: {res.text[:150]}")
            except Exception as e:
                print(f"[Telegram Error] Attempt {attempt + 1}/{max_retries}: {e}")
            if attempt < max_retries - 1:
                time.sleep(0.8)
        return False

    def notify_entry_signal(self, symbol, option_type, strike, entry_price, sl_price, target_price, qty=25, reason="", sl_pts=None, target_pts=None, alloc_info=None):
        if sl_pts is None:
            sl_pts = round(entry_price - sl_price, 1)
        if target_pts is None:
            target_pts = round(target_price - entry_price, 1)
        risk_per_lot = round(sl_pts * qty, 2)
        reward_per_lot = round(target_pts * qty, 2)
        now_str = datetime.now(IST).strftime("%I:%M %p | %d-%b-%Y")

        lots = max(1, qty // 25)
        lot_label = f"{lots} Lot" if lots == 1 else f"{lots} Lots"

        # 1. Play Audio Alarm
        self.play_sound("entry")

        # 2. Terminal Visual Alert
        terminal_alert = f"""
╔══════════════════════════════════════════════════════════════════════╗
║                    🔔 NIFTY ALGO SIGNAL: {option_type} BUY ALERT                      ║
╠══════════════════════════════════════════════════════════════════════╣
║  ⏰ Time        : {now_str:<46} ║
║  📌 Action      : BUY {option_type:<41} ║
║  🎯 Strike      : {symbol} {strike} {option_type:<32} ║
║  📦 Quantity    : {qty} Qty ({lot_label:<10})                         ║
║  💵 Est. Price  : ₹{entry_price:<44.2f} ║
║  🛑 Stop-Loss   : ₹{sl_price:<7.2f} (-{sl_pts:.1f} pts | Risk: ₹{risk_per_lot:<12.2f}) ║
║  🎯 Target 1:2  : ₹{target_price:<7.2f} (+{target_pts:.1f} pts | Gain: ₹{reward_per_lot:<12.2f}) ║
║  ⏳ Time Stop   : 75 Mins (Theta Protection Exit)                    ║
║  📊 Setup Rule  : {reason:<46} ║
╚══════════════════════════════════════════════════════════════════════╝
"""
        print(terminal_alert)

        alloc_line = ""
        if alloc_info:
            alloc_line = (
                f"💰 *Invested:* `₹{alloc_info['invest_amount']:,.0f}` _({alloc_info['alloc_pct']:.1f}% of ₹{alloc_info['available_balance']:,.0f})_\n"
                f"🏦 *Cash Reserve:* `₹{alloc_info['reserve_left']:,.0f}` _({alloc_info['note']})_\n"
            )

        # 3. Telegram Message
        telegram_msg = (
            f"🔔 *NIFTY ALGO SIGNAL: BUY {option_type}*\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📌 *Action:* BUY `{option_type}`\n"
            f"🎯 *Strike:* `{symbol} {strike} {option_type}`\n"
            f"📦 *Quantity:* `{qty} ({lot_label})`\n"
            f"💵 *Est. Entry:* `₹{entry_price:.2f}`\n"
            f"{alloc_line}"
            f"🛑 *Stop-Loss:* `₹{sl_price:.2f}` _(-{sl_pts:.1f} pts | Risk: ₹{risk_per_lot:.0f})_\n"
            f"🎯 *Target (1:2):* `₹{target_price:.2f}` _(+{target_pts:.1f} pts | Reward: ₹{reward_per_lot:.0f})_\n"
            f"⏳ *Theta Limit:* 75 Mins\n"
            f"📊 *Reason:* {reason}\n"
            f"💡 *Groww Rule:* Punch in Groww, set SL at -{sl_pts:.0f} pts & Target at +{target_pts:.0f} pts from your fill price\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"⏰ _{now_str}_"
        )
        sent = self.send_telegram_message(telegram_msg)
        if sent:
            print("[Telegram] Alert delivered to your phone successfully.")

    def notify_trailing_sl_lock(self, symbol, option_type, strike, entry_price, new_sl_price, current_spot):
        """Sends an immediate Telegram alert when +1.4R is reached and +0.5R trailing SL locks profit."""
        now_str = datetime.now(IST).strftime("%I:%M %p | %d-%b-%Y")
        locked_pts = round(new_sl_price - entry_price, 1)
        print(f"[Telegram] Trailing SL Locked (+0.5R): {symbol} {strike} {option_type} New SL ₹{new_sl_price:.2f}")
        telegram_msg = (
            f"🛡️ *TRAILING SL LOCKED (+0.5R PROFIT)*\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🎯 *Contract:* `{symbol} {strike} {option_type}`\n"
            f"📍 *Nifty Spot:* `{current_spot:,.2f}`\n"
            f"💵 *Entry Price:* `₹{entry_price:.2f}`\n"
            f"🔒 *New Safe SL:* `₹{new_sl_price:.2f}` _(+{locked_pts:.1f} pts Locked!)_\n"
            f"💡 *Groww Action:* Apne broker app me SL modify karke *₹{new_sl_price:.0f}* par upar le aao — ab is trade me loss nahi hoga!\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"⏰ _{now_str}_"
        )
        self.send_telegram_message(telegram_msg)

    def notify_jackpot_runner_lock(self, symbol, option_type, strike, entry_price, new_sl_price, current_spot, lock_r=1.95):
        """Sends a high-priority Telegram alert when 1:2 hits and Jackpot Runner Trail locks +1.95R profit."""
        now_str = datetime.now(IST).strftime("%I:%M %p | %d-%b-%Y")
        locked_pts = round(new_sl_price - entry_price, 1)
        print(f"[Telegram] Jackpot Runner Active (+{lock_r}R): {symbol} {strike} {option_type} SL Locked ₹{new_sl_price:.2f}")
        telegram_msg = (
            f"🚀 *JACKPOT RUNNER ACTIVE (+{lock_r:g}R LOCKED!)*\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🎯 *Contract:* `{symbol} {strike} {option_type}`\n"
            f"📍 *Nifty Spot:* `{current_spot:,.2f}`\n"
            f"💵 *Entry Price:* `₹{entry_price:.2f}`\n"
            f"🔒 *Locked SL Floor:* `₹{new_sl_price:.2f}` _(+{locked_pts:.1f} pts Guaranteed!)_\n"
            f"💡 *Big-Player Action:* 1:2 Target HIT! Groww me exit mat karo — SL ko *₹{new_sl_price:.0f}* par set karke bada move (`1:3 / 1:5+`) ride karo!\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"⏰ _{now_str}_"
        )
        self.send_telegram_message(telegram_msg)

    def notify_trail_stepup(self, symbol, option_type, strike, entry_price, new_sl_price, current_spot):
        """Sends an update whenever Jackpot Runner ratchets Trailing SL up significantly (>= ₹5)."""
        now_str = datetime.now(IST).strftime("%I:%M %p | %d-%b-%Y")
        locked_pts = round(new_sl_price - entry_price, 1)
        print(f"[Telegram] Trail SL Raised: {symbol} {strike} {option_type} -> ₹{new_sl_price:.2f}")
        telegram_msg = (
            f"📈 *RUNNER SL RAISED UP!*\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🎯 *Contract:* `{symbol} {strike} {option_type}`\n"
            f"📍 *Nifty Spot:* `{current_spot:,.2f}`\n"
            f"🔒 *New Trailing SL:* `₹{new_sl_price:.2f}` _(+{locked_pts:.1f} pts Locked!)_\n"
            f"💡 *Action:* Groww me SL ko upar *₹{new_sl_price:.0f}* par shift kar dein!\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"⏰ _{now_str}_"
        )
        self.send_telegram_message(telegram_msg)

    def notify_system_alert(self, emoji, title, body_lines):
        """Sends a formatted system/risk-guard notification to Telegram."""
        now_str = datetime.now(IST).strftime("%I:%M %p | %d-%b-%Y")
        details = "\n".join(body_lines)
        print(f"[Telegram System Alert] {title}")
        telegram_msg = (
            f"{emoji} *{title}*\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"{details}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"⏰ _{now_str}_"
        )
        return self.send_telegram_message(telegram_msg)

    def notify_exit_signal(self, symbol, option_type, strike, exit_price, pnl, exit_reason="", trades_today=1, max_trades=5):
        now_str = datetime.now(IST).strftime("%I:%M %p | %d-%b-%Y")
        emoji = "🎯 TARGET HIT!" if pnl > 0 else "🛑 STOP-LOSS EXIT"
        status_label = f"Trades: {trades_today} / {max_trades} Done Today"
        
        self.play_sound("exit")

        terminal_alert = f"""
╔══════════════════════════════════════════════════════════════════════╗
║                    {emoji:<49} ║
╠══════════════════════════════════════════════════════════════════════╣
║  ⏰ Time        : {now_str:<46} ║
║  🎯 Strike      : {symbol} {strike} {option_type:<32} ║
║  💵 Exit Price  : ₹{exit_price:<44.2f} ║
║  💰 Net P&L     : ₹{pnl:<44.2f} ║
║  📌 Exit Reason : {exit_reason:<46} ║
║  🛡️ Status      : {status_label:<46} ║
╚══════════════════════════════════════════════════════════════════════╝
"""
        print(terminal_alert)

        telegram_msg = (
            f"*{emoji}*\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🎯 *Contract:* `{symbol} {strike} {option_type}`\n"
            f"💵 *Exit Price:* `₹{exit_price:.2f}`\n"
            f"💰 *Net P&L:* `₹{pnl:+.2f}`\n"
            f"📌 *Reason:* {exit_reason}\n"
            f"🛡️ *Status:* {status_label}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"⏰ _{now_str}_"
        )
        self.send_telegram_message(telegram_msg)
