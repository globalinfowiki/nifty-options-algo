"""
Live Market Scanner & Virtual Paper Trading Engine:
Scans live 5-minute candles using:
1. Toby Crabel's 15-Minute Opening Range Breakout (ORB: 09:15 - 09:30 AM)
2. Perry Kaufman's Efficiency Ratio (KER)
3. Alexander Elder's 15m Higher Trend Alignment (Fibonacci 13/34 EMA)
4. Live Paper Trading OMS (Tracks Entry, Trailing SL, Target, Theta Time-Stop & Real Net P&L)
5. Multi-Worker Safe State Persistence (data/scanner_state.json)
"""
import os
import json
from datetime import datetime, time as dtime
import pytz
import pandas as pd

from config import TradingConfig
from data_loader import MarketDataLoader
from strategy import MomentumOptionStrategy
from option_engine import OptionPricingEngine
from telegram_notifier import AlertNotifier
from persistence import persistence

IST = pytz.timezone("Asia/Kolkata")


def _atomic_write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, path)


class LiveSignalScanner:
    def __init__(self, telegram_token=None, telegram_chat_id=None):
        self.config = TradingConfig()
        token = telegram_token or self.config.TELEGRAM_BOT_TOKEN
        chat_id = telegram_chat_id or self.config.TELEGRAM_CHAT_ID

        self.loader = MarketDataLoader(instrument=self.config.INSTRUMENT, timeframe=self.config.TIMEFRAME)
        self.strategy = MomentumOptionStrategy(self.config)
        self.pricing = OptionPricingEngine(risk_free_rate=self.config.ANNUAL_RISK_FREE_RATE)
        self.notifier = AlertNotifier(bot_token=token, chat_id=chat_id)

        self.data_dir = os.path.join(os.path.dirname(__file__), "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self.active_trade_path = os.path.join(self.data_dir, "active_paper_trade.json")
        self.paper_history_path = os.path.join(self.data_dir, "paper_trades_history.csv")
        self.state_path = os.path.join(self.data_dir, "scanner_state.json")
        self.activity_path = os.path.join(self.data_dir, "activity_log.json")

        saved_state = persistence.get_json("scanner_state")
        self.last_scanned_candle = None
        self.last_scanned_candle_str = str(saved_state.get("last_candle_time", "")) if isinstance(saved_state, dict) else ""
        self._consecutive_empty_scans = 0
        self._last_feed_alert_at = None
        self._last_blocked_signal_candle = None
        self.active_trade = self._load_active_trade()
        self.today_trades_done = self._count_today_trades()

    def _claim_daily_alert(self, alert_key, today_str):
        """Returns True once per day across container restarts using persistent alert_dates store."""
        dates = persistence.get_json("alert_dates")
        if not isinstance(dates, dict):
            dates = {}
        if dates.get(alert_key) == today_str:
            return False
        dates[alert_key] = today_str
        persistence.set_json("alert_dates", dates)
        return True

    def log_activity(self, category, title, detail="", spot=None):
        """Appends a timestamped activity event to persistent storage (latest 50 kept)."""
        ev = {
            "time_ist": datetime.now(IST).strftime("%d-%b %I:%M:%S %p"),
            "category": category,
            "title": title,
            "detail": detail,
            "spot": round(float(spot), 2) if spot is not None else None
        }
        persistence.append_to_list("activity_log", ev, max_items=50, prepend=True)

    def _explain_decision(self, eval_candle, candle_time, spot_price, orb_high, orb_low, trend_15m, ker, signal):
        """Produces a clear human-readable reason for what the algo decided on this candle."""
        if signal == 1:
            return "CE Breakout Signal Passed All Filters"
        if signal == -1:
            return "PE Breakdown Signal Passed All Filters"
        if self.active_trade is not None:
            return f"Managing Open {self.active_trade['strike']} {self.active_trade['type']} (LTP ₹{self.active_trade.get('current_ltp', '--')})"
        if self.today_trades_done >= self.config.MAX_TRADES_PER_DAY:
            return "Daily Max Trade Limit Complete (Resting)"
        if orb_low <= spot_price <= orb_high:
            return f"Inside ORB Box ({orb_low} - {orb_high}) — Waiting for Breakout"

        blockers = []
        mode = getattr(self.config, "TRADING_MODE", "balanced").lower()
        ker_req = 0.38 if mode == "sniper" else getattr(self.config, "KER_THRESHOLD", 0.22)
        st_dir = int(eval_candle.get("SuperTrend_Direction", 0))
        bar_range = float(eval_candle.get("High", spot_price)) - float(eval_candle.get("Low", spot_price))
        bar_atr = float(eval_candle.get("ATR", 25.0))
        if bar_atr > 0 and bar_range > (bar_atr * 3.0):
            blockers.append(f"Anti-Spike Guard (Bar {bar_range:.1f} > 3x ATR)")
        if ker <= ker_req:
            blockers.append(f"Low Momentum KER {ker:.2f} <= {ker_req}")
        if spot_price > orb_high:
            if trend_15m != "BULLISH":
                blockers.append("15m Trend BEARISH")
            if st_dir != 1:
                blockers.append("SuperTrend Red")
        elif spot_price < orb_low:
            if trend_15m != "BEARISH":
                blockers.append("15m Trend BULLISH")
            if st_dir != -1:
                blockers.append("SuperTrend Green")
        if not blockers:
            blockers.append("Outside Entry Window / Waiting Fresh Cross")
        return "Filtered: " + ", ".join(blockers)

    def _load_active_trade(self):
        trade = persistence.get_json("active_paper_trade")
        if trade and trade.get("status") == "OPEN":
            return trade
        return None

    def _save_active_trade(self, trade):
        if trade is None:
            persistence.set_json("active_paper_trade", None)
            if os.path.exists(self.active_trade_path):
                try:
                    os.remove(self.active_trade_path)
                except Exception:
                    pass
        else:
            persistence.set_json("active_paper_trade", trade)

    def _count_today_trades(self):
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        records = persistence.get_list("paper_trades_history", legacy_csv="paper_trades_history.csv")
        count = sum(1 for r in records if str(r.get("entry_time", "")).startswith(today_str))
        if self.active_trade and str(self.active_trade.get("entry_time", "")).startswith(today_str):
            count += 1
        return count

    def _get_today_realized_pnl(self):
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        records = persistence.get_list("paper_trades_history", legacy_csv="paper_trades_history.csv")
        return float(sum(float(r.get("net_pnl", 0.0)) for r in records if str(r.get("entry_time", "")).startswith(today_str)))

    def _get_available_balance(self):
        records = persistence.get_list("paper_trades_history", legacy_csv="paper_trades_history.csv")
        total_realized = sum(float(r.get("net_pnl", 0.0)) for r in records)
        return round(float(self.config.INITIAL_CAPITAL) + total_realized, 2)

    def _record_closed_trade(self, trade):
        record = {
            "entry_time": trade["entry_time"],
            "exit_time": trade["exit_time"],
            "type": trade["type"],
            "strike": trade["strike"],
            "qty": trade["qty"],
            "entry_spot": round(trade["entry_spot"], 2),
            "exit_spot": round(trade["exit_spot"], 2),
            "entry_premium": round(trade["entry_premium"], 2),
            "exit_premium": round(trade["exit_premium"], 2),
            "gross_pnl": round(trade["gross_pnl"], 2),
            "costs": round(trade["costs"], 2),
            "net_pnl": round(trade["net_pnl"], 2),
            "exit_reason": trade["exit_reason"]
        }
        persistence.append_to_list("paper_trades_history", record, legacy_csv="paper_trades_history.csv")
        is_new = not os.path.exists(self.paper_history_path)
        cols = list(record.keys())
        with open(self.paper_history_path, "a", encoding="utf-8") as f:
            if is_new:
                f.write(",".join(cols) + "\n")
            f.write(",".join(str(record[c]) for c in cols) + "\n")

    def _evaluate_active_trade(self, eval_candle, candle_time):
        """Evaluates open paper trade against newly closed 5m candle using exact Backtester rules."""
        trade = self.active_trade
        if not trade or trade.get("status") != "OPEN":
            return None

        # Only evaluate candles strictly after the entry candle
        if str(candle_time) <= str(trade["entry_time"]):
            return None

        trade["bars_held"] = int(trade.get("bars_held", 0)) + 1
        minutes_held = trade["bars_held"] * 5

        current_spot = float(eval_candle["Close"])
        spot_high = float(eval_candle["High"])
        spot_low = float(eval_candle["Low"])
        bar_tod = candle_time.time() if hasattr(candle_time, "time") else datetime.now(IST).time()

        exit_triggered = False
        exit_price = 0.0
        exit_reason = ""
        delta = float(trade.get("delta", 0.52))
        entry_spot = float(trade["entry_spot"])
        entry_prem = float(trade["entry_premium"])
        risk_spot_pts = float(trade["initial_risk_pts"])

        runner_enabled = getattr(self.config, "RUNNER_MODE_ENABLED", True)
        lock_r = getattr(self.config, "RUNNER_LOCK_R", 1.95)
        trail_r = getattr(self.config, "RUNNER_TRAIL_R", 0.45)

        is_ce = (trade["type"] == "CE")
        sign = 1.0 if is_ce else -1.0
        favorable_spot = spot_high if is_ce else spot_low
        adverse_spot = spot_low if is_ce else spot_high
        prev_best = float(trade.get("best_spot", entry_spot))
        trade["best_spot"] = round(max(prev_best, favorable_spot) if is_ce else min(prev_best, favorable_spot), 2)

        # Stage 1: +1.4R -> Lock +0.5R Profit & Notify
        trail_trigger = entry_spot + sign * (risk_spot_pts * 1.4)
        if ((is_ce and spot_high >= trail_trigger) or (not is_ce and spot_low <= trail_trigger)) and not trade.get("trailed_to_be", False):
            trade["sl_spot"] = round(entry_spot + sign * (risk_spot_pts * 0.5), 2)
            trade["sl_price"] = round(entry_prem + (risk_spot_pts * 0.5 * delta), 2)
            trade["trailed_to_be"] = True
            self.log_activity("RISK", f"Trailing SL Locked (+0.5R) on {trade['strike']} {trade['type']}", f"New SL: ₹{trade['sl_price']}", current_spot)
            self.notifier.notify_trailing_sl_lock(
                symbol=self.config.INSTRUMENT,
                option_type=trade["type"],
                strike=trade["strike"],
                entry_price=entry_prem,
                new_sl_price=trade["sl_price"],
                current_spot=current_spot
            )

        # Stage 2: 1:2 Hit -> Activate Jackpot Runner Mode (+1.95R Lock + 0.45R Ratchet Trail)
        if runner_enabled:
            target_hit = (spot_high >= trade["target_spot"]) if is_ce else (spot_low <= trade["target_spot"])
            just_activated = False
            if target_hit and not trade.get("runner_active", False):
                trade["runner_active"] = True
                just_activated = True

            if trade.get("runner_active", False):
                lock_floor = entry_spot + sign * (risk_spot_pts * lock_r)
                ratchet_sl = float(trade["best_spot"]) - sign * (risk_spot_pts * trail_r)
                new_sl_spot = max(trade["sl_spot"], lock_floor, ratchet_sl) if is_ce else min(trade["sl_spot"], lock_floor, ratchet_sl)
                new_sl_spot = round(new_sl_spot, 2)
                if new_sl_spot != trade["sl_spot"] or just_activated:
                    trade["sl_spot"] = new_sl_spot
                    locked_spot_move = sign * (new_sl_spot - entry_spot)
                    trade["sl_price"] = round(max(0.5, entry_prem + (locked_spot_move * delta)), 2)

                if just_activated:
                    trade["last_notified_sl"] = trade["sl_price"]
                    self.log_activity("RISK", f"Jackpot Runner Active (+{lock_r}R) on {trade['strike']} {trade['type']}", f"Trail SL: ₹{trade['sl_price']}", current_spot)
                    self.notifier.notify_jackpot_runner_lock(
                        symbol=self.config.INSTRUMENT,
                        option_type=trade["type"],
                        strike=trade["strike"],
                        entry_price=entry_prem,
                        new_sl_price=trade["sl_price"],
                        current_spot=current_spot,
                        lock_r=lock_r
                    )

        if (is_ce and adverse_spot <= trade["sl_spot"]) or (not is_ce and adverse_spot >= trade["sl_spot"]):
            exit_triggered = True
            gain_pts = sign * (trade["sl_spot"] - entry_spot) * delta
            exit_price = max(0.5, entry_prem + gain_pts)
            if trade.get("runner_active", False):
                exit_reason = "Jackpot Runner Trail"
            elif trade.get("trailed_to_be"):
                exit_reason = "Trailed Stop (Profit Locked +0.5R)"
            else:
                exit_reason = "Stop-Loss Hit"
        elif (not runner_enabled) and ((is_ce and spot_high >= trade["target_spot"]) or (not is_ce and spot_low <= trade["target_spot"])):
            exit_triggered = True
            gain_pts = sign * (trade["target_spot"] - entry_spot) * delta
            exit_price = entry_prem + gain_pts
            exit_reason = f"Target Hit (1:{self.config.RISK_REWARD_RATIO:g} R:R)"

        if not exit_triggered:
            # Square off at 15:10 IST or if bar date already passed entry date (e.g., server restarted next day)
            entry_date_str = str(trade["entry_time"])[:10]
            candle_date_str = str(candle_time)[:10]
            if candle_date_str > entry_date_str or bar_tod >= dtime(15, 10):
                exit_triggered = True
                if trade.get("runner_active", False):
                    exit_price = max(0.5, entry_prem + sign * (current_spot - entry_spot) * delta)
                else:
                    exit_price = self.pricing.simulate_option_trade_price(
                        entry_spot, current_spot, entry_prem,
                        option_type=trade["type"], delta=delta, minutes_in_trade=minutes_held
                    )
                exit_reason = "Intraday Square-off (15:10)"
            elif (not trade.get("runner_active", False)) and minutes_held >= self.config.MAX_TRADE_DURATION_MINS:
                exit_triggered = True
                exit_price = self.pricing.simulate_option_trade_price(
                    entry_spot, current_spot, entry_prem,
                    option_type=trade["type"], delta=delta, minutes_in_trade=minutes_held
                )
                exit_reason = "Time-Stop Exit (Theta Protection)"

        # Update live mark-to-market preview while open
        live_est = self.pricing.simulate_option_trade_price(
            entry_spot, current_spot, entry_prem,
            option_type=trade["type"], delta=delta, minutes_in_trade=minutes_held
        )
        trade["current_ltp"] = round(float(live_est), 2)
        trade["unrealized_pnl"] = round((live_est - entry_prem) * trade["qty"], 2)

        if not exit_triggered:
            if trade.get("runner_active", False):
                prev_notified = float(trade.get("last_notified_sl", trade["sl_price"]))
                if (float(trade["sl_price"]) - prev_notified) >= 5.0:
                    trade["last_notified_sl"] = trade["sl_price"]
                    self.log_activity("RISK", f"Runner SL Raised on {trade['strike']} {trade['type']}", f"New Trail SL: ₹{trade['sl_price']}", current_spot)
                    self.notifier.notify_trail_stepup(
                        symbol=self.config.INSTRUMENT,
                        option_type=trade["type"],
                        strike=trade["strike"],
                        entry_price=entry_prem,
                        new_sl_price=trade["sl_price"],
                        current_spot=current_spot
                    )
            self._save_active_trade(trade)
            return None

        # Finalize closed trade
        net_exit_prem = round(max(0.1, float(exit_price) - self.config.SLIPPAGE_POINTS), 2)
        lots = max(1, int(round(trade["qty"] / 65)))
        costs = round((self.config.BROKERAGE_PER_ORDER * 2) + (self.config.STT_AND_TAXES_PER_LOT * lots), 2)
        gross_pnl = round((net_exit_prem - entry_prem) * trade["qty"], 2)
        net_pnl = round(gross_pnl - costs, 2)

        trade["status"] = "CLOSED"
        trade["exit_time"] = str(candle_time)
        trade["exit_spot"] = round(current_spot, 2)
        trade["exit_premium"] = net_exit_prem
        trade["gross_pnl"] = gross_pnl
        trade["costs"] = costs
        trade["net_pnl"] = net_pnl
        trade["exit_reason"] = exit_reason

        self._record_closed_trade(trade)
        self._save_active_trade(None)
        self.active_trade = None
        self.log_activity(
            "EXIT",
            f"Paper Trade Closed: NIFTY {trade['strike']} {trade['type']} ({exit_reason})",
            f"Exit ₹{net_exit_prem} | Net P&L: ₹{net_pnl:+.2f}",
            current_spot
        )

        self.notifier.notify_exit_signal(
            symbol=self.config.INSTRUMENT,
            option_type=trade["type"],
            strike=trade["strike"],
            exit_price=net_exit_prem,
            pnl=net_pnl,
            exit_reason=exit_reason,
            trades_today=self.today_trades_done,
            max_trades=self.config.MAX_TRADES_PER_DAY
        )
        return trade

    def _publish_state(self, scan_res):
        now_ist = datetime.now(IST)
        market_open = (now_ist.weekday() <= 4) and (
            now_ist.replace(hour=9, minute=15, second=0, microsecond=0)
            <= now_ist <=
            now_ist.replace(hour=15, minute=30, second=0, microsecond=0)
        )
        state = {
            "status": "Active & Scanning",
            "last_scan_ist": now_ist.strftime("%d-%b-%Y %I:%M:%S %p") + ("" if market_open else " (Market Closed)"),
            "last_spot": scan_res["spot"],
            "last_ker": scan_res["ker"],
            "trend_15m": scan_res["trend_15m"],
            "orb_high": scan_res["orb_high"],
            "orb_low": scan_res["orb_low"],
            "today_trades": self.today_trades_done,
            "is_market_open": market_open,
            "last_candle_time": scan_res.get("candle_time", self.last_scanned_candle_str),
            "updated_at_ist": now_ist.isoformat()
        }
        persistence.set_json("scanner_state", state)

    def scan_once(self):
        """Scans latest closed 5m candle, manages open paper position, and fires validated entries."""
        self.today_trades_done = self._count_today_trades()

        now_ist = datetime.now(IST)
        df = self.loader.fetch_data(period="5d", interval="5m")
        if df.empty:
            self._consecutive_empty_scans += 1
            print("[Scanner] No market data received.")
            is_open_win = now_ist.weekday() < 5 and dtime(9, 15) <= now_ist.time() <= dtime(15, 30)
            if is_open_win and self._consecutive_empty_scans >= 5:
                cooldown_ok = (self._last_feed_alert_at is None) or ((now_ist - self._last_feed_alert_at).total_seconds() >= 1800)
                if cooldown_ok:
                    self._last_feed_alert_at = now_ist
                    self.log_activity("SYSTEM", "Market Data Feed Delay Warning", f"{self._consecutive_empty_scans} empty scans from Yahoo Finance")
                    self.notifier.notify_system_alert(
                        "⚠️", "LIVE DATA FEED DELAY",
                        [
                            f"📡 *Status:* {self._consecutive_empty_scans} consecutive empty scans",
                            "📌 *Cause:* Yahoo Finance temporary feed gap",
                            "🛡️ *Action:* Algo retrying automatically every 60s."
                        ]
                    )
            return None

        self._consecutive_empty_scans = 0
        df_signals = self.strategy.generate_signals(df)
        latest_candle = df_signals.iloc[-1]
        candle_end_time = latest_candle.name + pd.Timedelta(minutes=5)

        # Evaluate only confirmed closed 5-min candles to prevent mid-bar false wicks
        if now_ist < candle_end_time and len(df_signals) > 1:
            eval_candle = df_signals.iloc[-2]
        else:
            eval_candle = latest_candle

        candle_time = eval_candle.name
        spot_price = float(eval_candle["Close"])
        ker = float(eval_candle.get("KER", 0.0))
        atr = float(eval_candle.get("ATR", 25.0)) if not pd.isna(eval_candle.get("ATR")) else 25.0
        trend_15m = "BULLISH" if eval_candle.get("Trend_15M", 1) == 1 else "BEARISH"
        orb_high = round(float(eval_candle.get("ORB_High", 0.0)), 2)
        orb_low = round(float(eval_candle.get("ORB_Low", 0.0)), 2)
        signal = int(eval_candle.get("Signal", 0))

        base_res = {
            "candle_time": str(candle_time),
            "spot": round(spot_price, 2),
            "ker": round(ker, 2),
            "trend_15m": trend_15m,
            "orb_high": orb_high,
            "orb_low": orb_low,
            "signal": signal,
            "trade": None
        }

        if self.last_scanned_candle == candle_time or (self.last_scanned_candle_str and str(candle_time) == self.last_scanned_candle_str):
            self.last_scanned_candle = candle_time
            self._publish_state(base_res)
            return base_res

        self.last_scanned_candle = candle_time
        self.last_scanned_candle_str = str(candle_time)
        print(f"[Scanner {now_ist.strftime('%H:%M:%S')}] Candle: {candle_time} | Spot: {spot_price:.2f} | 15m: {trend_15m} | KER: {ker:.2f} | Signal: {signal}")

        # 1. Monitor open paper position first (even if max daily trades already reached)
        if self.active_trade is not None:
            self._evaluate_active_trade(eval_candle, candle_time)

        # 2. Record scan into daily audit log (DB + CSV)
        try:
            scan_rec = {
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "candle_time": str(candle_time),
                "spot": round(spot_price, 2),
                "trend_15m": trend_15m,
                "ker": round(ker, 2),
                "orb_high": round(orb_high, 2),
                "orb_low": round(orb_low, 2),
                "signal": int(signal),
            }
            persistence.append_to_list("live_scan_history", scan_rec, max_items=200, legacy_csv="live_scan_history.csv")
            log_path = os.path.join(self.data_dir, "live_scan_history.csv")
            is_new = not os.path.exists(log_path)
            with open(log_path, "a", encoding="utf-8") as f:
                if is_new:
                    f.write("timestamp,candle_time,spot,trend_15m,ker,orb_high,orb_low,signal\n")
                f.write(f"{scan_rec['timestamp']},{candle_time},{spot_price:.2f},{trend_15m},{ker:.2f},{orb_high:.2f},{orb_low:.2f},{signal}\n")
        except Exception as e_log:
            print(f"[Log Error] {e_log}")

        # 3. Check for new entry (only on today's closed candle, inside limits, and when no trade is open)
        today_str = now_ist.strftime("%Y-%m-%d")
        is_today_candle = str(candle_time).startswith(today_str)
        daily_pnl = self._get_today_realized_pnl()
        kill_switch_hit = daily_pnl <= -abs(self.config.MAX_DAILY_LOSS)

        # Daily Risk Guard & Limit Telegram Alerts (once per day, zero spam)
        if is_today_candle and kill_switch_hit and self._claim_daily_alert("kill_switch", today_str):
            self.log_activity("RISK", "Daily Kill-Switch Triggered", f"Realized P&L: ₹{daily_pnl:+.2f} (Limit -₹{self.config.MAX_DAILY_LOSS:.0f})", spot_price)
            self.notifier.notify_system_alert(
                "🛑", "DAILY KILL-SWITCH TRIGGERED",
                [
                    f"📉 *Today Realized P&L:* `₹{daily_pnl:+.2f}`",
                    f"🛡️ *Max Loss Limit:* `-₹{self.config.MAX_DAILY_LOSS:.0f}`",
                    "🔒 *Action:* Paper OMS paused today to protect capital."
                ]
            )
        elif is_today_candle and not kill_switch_hit and self.active_trade is None and self.today_trades_done >= self.config.MAX_TRADES_PER_DAY and self._claim_daily_alert("max_trades", today_str):
            self.log_activity("RISK", "Daily Trade Limit Reached", f"{self.today_trades_done} / {self.config.MAX_TRADES_PER_DAY} Trades Completed", spot_price)
            self.notifier.notify_system_alert(
                "✅", "DAILY TRADE LIMIT REACHED",
                [
                    f"📊 *Trades Executed:* `{self.today_trades_done} / {self.config.MAX_TRADES_PER_DAY}`",
                    f"💰 *Today Realized P&L:* `₹{daily_pnl:+.2f}`",
                    "🛌 *Action:* Paper limit complete. Monitoring closed signals only."
                ]
            )

        # Even if Paper OMS guard paused auto-trades, notify user on Telegram when a fresh breakout fires
        if is_today_candle and signal in [1, -1] and (kill_switch_hit or self.today_trades_done >= self.config.MAX_TRADES_PER_DAY) and self.active_trade is None and self._last_blocked_signal_candle != str(candle_time):
            self._last_blocked_signal_candle = str(candle_time)
            guard_reason = "Daily Loss Kill-Switch Active" if kill_switch_hit else f"Max Trades ({self.config.MAX_TRADES_PER_DAY}) Reached"
            opt_t = "CE" if signal == 1 else "PE"
            stk = self.pricing.get_atm_strike(spot_price, step=50)
            self.log_activity("TELEGRAM", f"Signal Alert (Guard Active): {stk} {opt_t}", guard_reason, spot_price)
            self.notifier.notify_system_alert(
                "🔔", f"SIGNAL ALERT (GUARD ACTIVE): BUY {opt_t}",
                [
                    f"🎯 *Strike:* `NIFTY {stk} {opt_t}` @ Spot `{spot_price:,.2f}`",
                    f"📊 *15m / KER:* {trend_15m} | KER `{ker:.2f}`",
                    f"🛡️ *Paper Guard:* {guard_reason} (Manual discretion only)"
                ]
            )

        trade_info = None
        if (
            is_today_candle
            and self.active_trade is None
            and self.today_trades_done < self.config.MAX_TRADES_PER_DAY
            and not kill_switch_hit
            and signal in [1, -1]
            and atr > 0
        ):
            option_type = "CE" if signal == 1 else "PE"
            strike = self.pricing.get_atm_strike(spot_price, step=50)

            # Accurate Black-Scholes estimate calibrated to NSE Tuesday Weekly Expiry + Live India VIX
            live_iv = self.loader.fetch_live_vix(default_iv=self.config.DEFAULT_IV)
            bs_price, delta = self.pricing.estimate_live_option_price(
                spot=spot_price,
                strike=strike,
                option_type=option_type,
                now_ist=now_ist,
                iv=live_iv
            )
            entry_price = round(bs_price + self.config.SLIPPAGE_POINTS, 2)
            avail_bal = self._get_available_balance()
            alloc = self.pricing.compute_capital_allocation(
                available_balance=avail_bal,
                entry_price=entry_price,
                target_qty=self.config.LOT_SIZE,
                lot_step=65,
                initial_capital=self.config.INITIAL_CAPITAL,
                today_realized_pnl=daily_pnl,
                max_daily_loss=self.config.MAX_DAILY_LOSS,
            )

            if alloc["approved_qty"] <= 0:
                self.log_activity("RISK", f"Capital Guard Skipped: {strike} {option_type}", alloc["note"], spot_price)
                self.notifier.notify_system_alert(
                    "🛡️", "CAPITAL GUARD: TRADE SKIPPED",
                    [
                        f"🎯 *Setup:* `NIFTY {strike} {option_type}` @ `₹{entry_price:.2f}`",
                        f"💰 *Balance:* `₹{avail_bal:,.2f}`",
                        f"🚫 *Reason:* {alloc['note']}"
                    ]
                )
            else:
                approved_qty = alloc["approved_qty"]
                # Risk & Reward calibrated to Spot ATR + Option Delta
                risk_spot_pts = max(12.0, min(40.0, atr * 1.25))
                raw_sl_pts = round(risk_spot_pts * delta, 1)
                sl_pts = round(min(raw_sl_pts, max(6.0, entry_price * 0.45)), 1)
                risk_spot_pts = round(sl_pts / max(0.25, delta), 2)
                target_pts = round(sl_pts * self.config.RISK_REWARD_RATIO, 1)
                reward_spot_pts = round(risk_spot_pts * self.config.RISK_REWARD_RATIO, 2)

                sl_price = round(max(2.0, entry_price - sl_pts), 1)
                target_price = round(entry_price + target_pts, 1)
                sl_spot = round(spot_price - risk_spot_pts, 2) if option_type == "CE" else round(spot_price + risk_spot_pts, 2)
                target_spot = round(spot_price + reward_spot_pts, 2) if option_type == "CE" else round(spot_price - reward_spot_pts, 2)

                mode_label = getattr(self.config, "TRADING_MODE", "balanced").upper()
                reason = f"{mode_label} ORB + ST + 15m {trend_15m} (KER {ker:.2f}, VIX {live_iv * 100:.1f}%)"

                self.notifier.notify_entry_signal(
                    symbol=self.config.INSTRUMENT,
                    option_type=option_type,
                    strike=strike,
                    entry_price=entry_price,
                    sl_price=sl_price,
                    target_price=target_price,
                    qty=approved_qty,
                    reason=reason,
                    sl_pts=sl_pts,
                    target_pts=target_pts,
                    alloc_info=alloc
                )

                # Open Virtual Paper Trade in persistent OMS
                self.active_trade = {
                    "status": "OPEN",
                    "entry_time": str(candle_time),
                    "type": option_type,
                    "strike": strike,
                    "qty": int(approved_qty),
                    "delta": delta,
                    "entry_spot": round(spot_price, 2),
                    "best_spot": round(spot_price, 2),
                    "entry_premium": entry_price,
                    "invest_amount": alloc["invest_amount"],
                    "reserve_left": alloc["reserve_left"],
                    "alloc_note": alloc["note"],
                    "sl_spot": sl_spot,
                    "target_spot": target_spot,
                    "sl_price": sl_price,
                    "target_price": target_price,
                    "initial_risk_pts": risk_spot_pts,
                    "trailed_to_be": False,
                    "runner_active": False,
                    "bars_held": 0,
                    "current_ltp": entry_price,
                    "unrealized_pnl": 0.0,
                    "reason": reason
                }
                self._save_active_trade(self.active_trade)

                # Record entry signal in live trade journal (DB + CSV)
                try:
                    sig_rec = {
                        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "candle_time": str(candle_time),
                        "type": option_type,
                        "strike": int(strike),
                        "spot": round(spot_price, 2),
                        "entry_price": round(entry_price, 2),
                        "sl_price": round(sl_price, 2),
                        "target_price": round(target_price, 2),
                        "qty": int(approved_qty),
                        "reason": reason,
                    }
                    persistence.append_to_list("live_trade_journal", sig_rec, legacy_csv="live_trade_journal.csv")
                    journal_path = os.path.join(self.data_dir, "live_trade_journal.csv")
                    is_new_j = not os.path.exists(journal_path)
                    with open(journal_path, "a", encoding="utf-8") as f_j:
                        if is_new_j:
                            f_j.write("timestamp,candle_time,type,strike,spot,entry_price,sl_price,target_price,qty,reason\n")
                        f_j.write(f"{sig_rec['timestamp']},{candle_time},{option_type},{strike},{spot_price:.2f},{entry_price:.2f},{sl_price:.2f},{target_price:.2f},{approved_qty},{reason}\n")
                except Exception as e_j:
                    print(f"[Journal Error] {e_j}")

                self.today_trades_done = self._count_today_trades()
                trade_info = {
                    "strike": strike,
                    "type": option_type,
                    "entry": entry_price,
                    "sl": sl_price,
                    "target": target_price,
                    "qty": int(approved_qty),
                    "invest_amount": alloc["invest_amount"]
                }
                self.log_activity(
                    "TRADE",
                    f"Paper BUY Opened: NIFTY {strike} {option_type} ({approved_qty} Qty)",
                    f"Entry ₹{entry_price} | Invested ₹{alloc['invest_amount']:,.0f} ({alloc['alloc_pct']}%) | Reserve ₹{alloc['reserve_left']:,.0f} | {alloc['note']}",
                    spot_price
                )
        else:
            decision_msg = self._explain_decision(eval_candle, candle_time, spot_price, orb_high, orb_low, trend_15m, ker, signal)
            cat = "FILTER" if "Filtered:" in decision_msg else "SCAN"
            self.log_activity(
                cat,
                f"5m Candle {str(candle_time)[11:16]} Scanned — {decision_msg}",
                f"15m: {trend_15m} | KER: {ker:.2f} | ORB: {orb_low} - {orb_high}",
                spot_price
            )

        base_res["trade"] = trade_info
        self._publish_state(base_res)
        return base_res


if __name__ == "__main__":
    print("=" * 70)
    print("   NIFTY 50 LIVE SCANNER + PAPER OMS   ")
    print("=" * 70)
    scanner = LiveSignalScanner()
    scanner.scan_once()
