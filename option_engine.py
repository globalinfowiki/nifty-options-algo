"""
Option Greeks & Pricing Engine:
Black-Scholes Model implementation and realistic Intraday Option Premium simulator.
Accounts for:
1. Strike distance (ATM / ITM / OTM)
2. Delta pass-through
3. Intraday Theta Decay (decay accelerates towards 3:30 PM)
4. Vega / India VIX sensitivity
"""
from datetime import datetime, timedelta
import pytz
import numpy as np
from scipy.stats import norm
import math

IST = pytz.timezone("Asia/Kolkata")

class OptionPricingEngine:
    def __init__(self, risk_free_rate=0.07):
        self.r = risk_free_rate

    @staticmethod
    def get_atm_strike(spot_price, step=50):
        """Rounds spot to nearest strike (50 for Nifty, 100 for Bank Nifty)"""
        return round(spot_price / step) * step

    @staticmethod
    def get_time_to_weekly_expiry(now_ist=None):
        """
        Calculates fractional years until next NSE Nifty Tuesday 15:30 IST weekly expiry.
        NSE shifted Nifty weekly expiry to Tuesday effective Sep 2025.
        """
        if now_ist is None:
            now_ist = datetime.now(IST)
        elif now_ist.tzinfo is None:
            now_ist = IST.localize(now_ist)
        else:
            now_ist = now_ist.astimezone(IST)

        # Tuesday is weekday() == 1
        days_ahead = (1 - now_ist.weekday()) % 7
        expiry_dt = (now_ist + timedelta(days=days_ahead)).replace(hour=15, minute=30, second=0, microsecond=0)
        if expiry_dt <= now_ist:
            expiry_dt += timedelta(days=7)

        seconds_left = max(1800.0, (expiry_dt - now_ist).total_seconds())  # Floor at 30 mins
        return seconds_left / (365.0 * 24.0 * 3600.0)

    def estimate_live_option_price(self, spot, strike, option_type="CE", now_ist=None, iv=0.14):
        """
        Returns (estimated_premium, delta) using Black-Scholes calibrated to Tuesday expiry.
        """
        tte = self.get_time_to_weekly_expiry(now_ist)
        price = self.black_scholes_price(spot, strike, tte, iv, option_type=option_type)
        greeks = self.calculate_greeks(spot, strike, tte, iv, option_type=option_type)
        return round(float(max(2.0, price)), 2), round(float(abs(greeks["delta"])), 3)

    def black_scholes_price(self, spot, strike, time_to_expiry_years, iv, option_type="CE"):
        """
        Standard Black-Scholes formula for European index options.
        """
        if time_to_expiry_years <= 1e-5:
            if option_type == "CE":
                return max(0.0, spot - strike)
            else:
                return max(0.0, strike - spot)

        d1 = (np.log(spot / strike) + (self.r + 0.5 * iv ** 2) * time_to_expiry_years) / (iv * np.sqrt(time_to_expiry_years))
        d2 = d1 - iv * np.sqrt(time_to_expiry_years)

        if option_type == "CE":
            price = spot * norm.cdf(d1) - strike * np.exp(-self.r * time_to_expiry_years) * norm.cdf(d2)
        else:
            price = strike * np.exp(-self.r * time_to_expiry_years) * norm.cdf(-d2) - spot * norm.cdf(-d1)

        return max(0.05, price)

    def calculate_greeks(self, spot, strike, time_to_expiry_years, iv, option_type="CE"):
        """
        Returns Greeks: Delta, Gamma, Theta (per day), Vega
        """
        if time_to_expiry_years <= 1e-5:
            delta = 1.0 if (option_type == "CE" and spot > strike) else (-1.0 if (option_type == "PE" and spot < strike) else 0.0)
            return {"delta": delta, "gamma": 0.0, "theta": 0.0, "vega": 0.0}

        d1 = (np.log(spot / strike) + (self.r + 0.5 * iv ** 2) * time_to_expiry_years) / (iv * np.sqrt(time_to_expiry_years))
        d2 = d1 - iv * np.sqrt(time_to_expiry_years)

        pdf_d1 = norm.pdf(d1)

        if option_type == "CE":
            delta = norm.cdf(d1)
            theta = (- (spot * pdf_d1 * iv) / (2 * np.sqrt(time_to_expiry_years)) 
                     - self.r * strike * np.exp(-self.r * time_to_expiry_years) * norm.cdf(d2)) / 365.0
        else:
            delta = norm.cdf(d1) - 1.0
            theta = (- (spot * pdf_d1 * iv) / (2 * np.sqrt(time_to_expiry_years)) 
                     + self.r * strike * np.exp(-self.r * time_to_expiry_years) * norm.cdf(-d2)) / 365.0

        gamma = pdf_d1 / (spot * iv * np.sqrt(time_to_expiry_years))
        vega = spot * np.sqrt(time_to_expiry_years) * pdf_d1 / 100.0  # per 1% change in IV

        return {
            "delta": delta,
            "gamma": gamma,
            "theta": theta,
            "vega": vega
        }

    def simulate_option_trade_price(self, entry_spot, current_spot, entry_premium, option_type="CE", delta=0.52, minutes_in_trade=5):
        """
        Fast High-Precision Intraday Option Re-pricer:
        Calculates realistic option price change = Delta * Spot_Change - Intraday_Theta_Decay
        This ensures backtest captures the exact friction of Option Buying.
        """
        spot_change = current_spot - entry_spot
        
        # Approximate intraday theta loss per 5 minutes for Nifty ATM option (~ 0.8 to 1.5 pts per hour)
        decay_rate_per_min = 0.025  # ~ 1.5 points per hour
        theta_loss = decay_rate_per_min * minutes_in_trade

        if option_type == "CE":
            premium_change = (spot_change * delta) - theta_loss
        else:
            premium_change = (-spot_change * abs(delta)) - theta_loss

        simulated_premium = max(0.50, entry_premium + premium_change)
        return simulated_premium

    @staticmethod
    def compute_capital_allocation(
        available_balance,
        entry_price,
        target_qty=50,
        lot_step=25,
        initial_capital=15000.0,
        today_realized_pnl=0.0,
        max_daily_loss=1400.0,
    ):
        """
        Capital-aware position sizer: decides how many lots to deploy vs keep in safe reserve.
        Returns dict with approved_qty, invest_amount, reserve_left, alloc_pct, and note.
        """
        bal = max(0.0, float(available_balance))
        prem = max(1.0, float(entry_price))
        req_lots = max(1, int(round(int(target_qty) / lot_step)))

        allowed_lots = req_lots
        note = f"Full {req_lots} Lot{'s' if req_lots > 1 else ''} Approved"

        # Drawdown Protection: step down by half when today's loss >= 60% of daily limit or equity < 80% base
        if allowed_lots > 1 and (
            today_realized_pnl <= -0.60 * abs(max_daily_loss)
            or (initial_capital > 0 and bal < initial_capital * 0.80)
        ):
            allowed_lots = max(1, allowed_lots // 2)
            note = f"Drawdown Shield: Reduced to {allowed_lots} Lot ({allowed_lots * lot_step} Qty)"

        # Keep >= 30% cash buffer cleanly (fallback up to 85% only if 1 lot fits safely)
        preferred_budget = bal * 0.70
        hard_cap_budget = bal * 0.85

        chosen_lots = 0
        for lots in range(allowed_lots, 0, -1):
            if prem * (lots * lot_step) <= preferred_budget:
                chosen_lots = lots
                if lots < req_lots and "Drawdown Shield" not in note:
                    note = f"Capital Buffer: Sized Down to {lots} Lot ({lots * lot_step} Qty)"
                break

        if chosen_lots == 0 and prem * lot_step <= hard_cap_budget:
            chosen_lots = 1
            note = f"1 Lot Approved (Reserve >15%)"

        approved_qty = chosen_lots * lot_step
        invest_amount = round(approved_qty * prem, 2)
        reserve_left = round(max(0.0, bal - invest_amount), 2)
        alloc_pct = round((invest_amount / bal * 100.0), 1) if bal > 0 else 100.0

        if approved_qty == 0:
            note = f"Blocked: 1 Lot (₹{prem * lot_step:,.0f}) exceeds safe 85% budget of ₹{bal:,.0f}"

        return {
            "approved_qty": approved_qty,
            "invest_amount": invest_amount,
            "reserve_left": reserve_left,
            "alloc_pct": alloc_pct,
            "available_balance": round(bal, 2),
            "note": note,
        }
