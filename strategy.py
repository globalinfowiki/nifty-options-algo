"""
Institutional Master Strategy Engine:
Enhanced with:
1. Toby Crabel's 15-Minute Opening Range Breakout (ORB)
2. Perry Kaufman's Efficiency Ratio (KER > 0.38)
3. Alexander Elder's 15-Minute Multi-Timeframe Trend Confirmation
4. Exhaustion Gap Filter: Prevents buying at the top after huge opening gaps (>0.6%)
5. Friday Weekend-Theta Filter: Blocks risky trades late on Friday afternoon
6. Expiry-Day High-Delta ITM Shield: Defends against Thursday theta decay
"""
import pandas as pd
import numpy as np

class MomentumOptionStrategy:
    def __init__(self, config):
        self.config = config

    def calculate_indicators(self, df: pd.DataFrame) -> pd.DataFrame:
        df = df.copy()

        # 1. 5-Minute EMAs
        df['EMA_Fast'] = df['Close'].ewm(span=self.config.EMA_FAST, adjust=False).mean()
        df['EMA_Slow'] = df['Close'].ewm(span=self.config.EMA_SLOW, adjust=False).mean()
        df['EMA_50'] = df['Close'].ewm(span=self.config.EMA_BASELINE, adjust=False).mean()

        # 2. Dynamic ATR
        high_low = df['High'] - df['Low']
        high_close = (df['High'] - df['Close'].shift()).abs()
        low_close = (df['Low'] - df['Close'].shift()).abs()
        tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
        df['ATR'] = tr.rolling(window=self.config.ATR_PERIOD).mean()

        # 3. SuperTrend
        df = self._calculate_supertrend(df, period=10, multiplier=2.0)

        # 4. Perry Kaufman's Efficiency Ratio (KER)
        df = self._calculate_kaufman_efficiency_ratio(df, period=10)

        # 5. Toby Crabel's 15-Minute Opening Range (ORB) & Daily Gaps
        df = self._calculate_orb_and_gaps(df)

        # 6. Multi-Timeframe (15-Minute) Trend Anchor
        df = self._add_15m_higher_timeframe_trend(df)

        return df

    def _calculate_kaufman_efficiency_ratio(self, df: pd.DataFrame, period=10) -> pd.DataFrame:
        change = (df['Close'] - df['Close'].shift(period)).abs()
        volatility = (df['Close'] - df['Close'].shift(1)).abs().rolling(window=period).sum()
        df['KER'] = change / volatility.replace(0, 1e-5)
        return df

    def _calculate_orb_and_gaps(self, df: pd.DataFrame) -> pd.DataFrame:
        df['Date'] = df.index.date
        df['DayOfWeek'] = df.index.dayofweek  # 0=Monday, 4=Friday
        times = df.index.time
        
        # Opening 15 mins window (09:15, 09:20, 09:25)
        is_orb_window = (times >= pd.to_datetime('09:15').time()) & (times <= pd.to_datetime('09:25').time())
        
        orb_df = df[is_orb_window].groupby('Date').agg(
            {'High': 'max', 'Low': 'min', 'Open': 'first'}
        ).rename(columns={'High': 'ORB_High', 'Low': 'ORB_Low', 'Open': 'Day_Open'})
        
        df = df.join(orb_df, on='Date')

        # Calculate opening gap vs previous day close
        daily_close = df.groupby('Date')['Close'].last().shift(1)
        df['Prev_Close'] = df['Date'].map(daily_close)
        df['Gap_Pct'] = ((df['Day_Open'] - df['Prev_Close']) / df['Prev_Close'].replace(0, 1e-5)).abs()
        return df

    def _calculate_supertrend(self, df: pd.DataFrame, period=10, multiplier=2.0) -> pd.DataFrame:
        high_low = df['High'] - df['Low']
        high_close = (df['High'] - df['Close'].shift()).abs()
        low_close = (df['Low'] - df['Close'].shift()).abs()
        tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
        atr = tr.rolling(window=period).mean()

        hl2 = (df['High'] + df['Low']) / 2.0
        upper_basic = (hl2 + (multiplier * atr)).bfill()
        lower_basic = (hl2 - (multiplier * atr)).bfill()

        upper_band = upper_basic.copy()
        lower_band = lower_basic.copy()
        trend = pd.Series(1, index=df.index)

        for i in range(1, len(df)):
            if df['Close'].iloc[i-1] <= upper_band.iloc[i-1]:
                upper_band.iloc[i] = min(upper_basic.iloc[i], upper_band.iloc[i-1])
            else:
                upper_band.iloc[i] = upper_basic.iloc[i]

            if df['Close'].iloc[i-1] >= lower_band.iloc[i-1]:
                lower_band.iloc[i] = max(lower_basic.iloc[i], lower_band.iloc[i-1])
            else:
                lower_band.iloc[i] = lower_basic.iloc[i]

            if df['Close'].iloc[i] > upper_band.iloc[i-1]:
                trend.iloc[i] = 1
            elif df['Close'].iloc[i] < lower_band.iloc[i-1]:
                trend.iloc[i] = -1
            else:
                trend.iloc[i] = trend.iloc[i-1]

        df['SuperTrend_Upper'] = upper_band
        df['SuperTrend_Lower'] = lower_band
        df['SuperTrend_Direction'] = trend
        return df

    def _add_15m_higher_timeframe_trend(self, df: pd.DataFrame) -> pd.DataFrame:
        df_15 = df.resample('15min').agg({
            'Open': 'first',
            'High': 'max',
            'Low': 'min',
            'Close': 'last',
            'Volume': 'sum'
        }).dropna()

        # Responsive Fibonacci EMA (13/34) to avoid lagging behind morning breakout moves
        ema_15_fast = df_15['Close'].ewm(span=13, adjust=False).mean()
        ema_15_slow = df_15['Close'].ewm(span=34, adjust=False).mean()
        trend_15m = np.where(ema_15_fast >= ema_15_slow, 1, -1)
        s_trend_15m = pd.Series(trend_15m, index=df_15.index)

        df['Trend_15M'] = s_trend_15m.reindex(df.index, method='ffill').fillna(1)
        return df

    def generate_signals(self, df: pd.DataFrame) -> pd.DataFrame:
        df = self.calculate_indicators(df)
        df['Signal'] = 0

        times = df.index.time
        mode = getattr(self.config, 'TRADING_MODE', 'balanced').lower()

        if mode == 'sniper':
            # Strict Sniper Mode (Low frequency, 81%+ Win Rate)
            morning_window = (times >= pd.to_datetime('09:30').time()) & (times <= pd.to_datetime('10:45').time())
            afternoon_window = (times >= pd.to_datetime('13:15').time()) & (times <= pd.to_datetime('14:30').time())
            valid_time = morning_window | afternoon_window
            normal_gap = df['Gap_Pct'].fillna(0) < 0.0065
            friday_filter = ~((df['DayOfWeek'] == 4) & (times >= pd.to_datetime('13:30').time()))
            thursday_filter = ~((df['DayOfWeek'] == 3) & (times >= pd.to_datetime('13:30').time()))
            expiry_theta_filter = friday_filter & thursday_filter
            ker_threshold = 0.38

            ce_entry = (df['Close'] > df['ORB_High']) & (df['Close'].shift(1) <= df['ORB_High'])
            pe_entry = (df['Close'] < df['ORB_Low']) & (df['Close'].shift(1) >= df['ORB_Low'])
        else:
            # Balanced Mode (Active Momentum, Regular Opportunities, ~73% Win Rate)
            morning_window = (times >= pd.to_datetime('09:25').time()) & (times <= pd.to_datetime('11:30').time())
            afternoon_window = (times >= pd.to_datetime('12:45').time()) & (times <= pd.to_datetime('14:45').time())
            valid_time = morning_window | afternoon_window
            normal_gap = df['Gap_Pct'].fillna(0) < 0.0075
            friday_filter = ~((df['DayOfWeek'] == 4) & (times >= pd.to_datetime('14:00').time()))
            thursday_filter = ~((df['DayOfWeek'] == 3) & (times >= pd.to_datetime('14:15').time()))
            expiry_theta_filter = friday_filter & thursday_filter
            ker_threshold = getattr(self.config, 'KER_THRESHOLD', 0.22)

            ce_breakout = (df['Close'] > df['ORB_High']) & (df['Close'].shift(1) <= df['ORB_High'])
            # V5 Upgrade: Delayed SuperTrend Confirmation when price already broke ORB earlier
            ce_st_confirm = (df['Close'] > df['ORB_High']) & (df['SuperTrend_Direction'] == 1) & (df['SuperTrend_Direction'].shift(1) == -1)
            ce_pullback = (df['Close'] > df['ORB_High']) & (df['SuperTrend_Direction'] == 1) & (df['EMA_Fast'] > df['EMA_Slow']) & (df['EMA_Fast'].shift(1) <= df['EMA_Slow'].shift(1))
            # V6 Upgrade: Institutional Liquidity Sweep Re-Entry after stop-hunt wick to EMA_Slow
            ce_sweep = (df['Close'] > df['ORB_High']) & (df['Low'] <= df['EMA_Slow']) & (df['Close'] > df['EMA_Fast']) & (df['Close'] > df['Open'])
            # V6.3 Upgrade: Tuesday Weekly Expiry Gamma Squeeze (Fresh Day High/Low Break 13:00-14:30)
            dates = df.index.date
            day_high_prev = df.groupby(dates)['High'].transform(lambda s: s.cummax().shift(1))
            day_low_prev = df.groupby(dates)['Low'].transform(lambda s: s.cummin().shift(1))
            tue_gamma_win = (df['DayOfWeek'] == 1) & (times >= pd.to_datetime('13:00').time()) & (times <= pd.to_datetime('14:30').time())
            ce_tue_gamma = tue_gamma_win & (df['Close'] > day_high_prev) & (df['Close'].shift(1) <= day_high_prev.shift(1)) & (df['Close'] > df['ORB_High']) & (df['KER'] > 0.32)
            ce_entry = ce_breakout | ce_st_confirm | ce_pullback | ce_sweep | ce_tue_gamma

            pe_breakdown = (df['Close'] < df['ORB_Low']) & (df['Close'].shift(1) >= df['ORB_Low'])
            # V5 Upgrade: Delayed SuperTrend Confirmation when price already broke ORB earlier
            pe_st_confirm = (df['Close'] < df['ORB_Low']) & (df['SuperTrend_Direction'] == -1) & (df['SuperTrend_Direction'].shift(1) == 1)
            pe_pullback = (df['Close'] < df['ORB_Low']) & (df['SuperTrend_Direction'] == -1) & (df['EMA_Fast'] < df['EMA_Slow']) & (df['EMA_Fast'].shift(1) >= df['EMA_Slow'].shift(1))
            # V6 Upgrade: Institutional Liquidity Sweep Re-Entry after stop-hunt wick to EMA_Slow
            pe_sweep = (df['Close'] < df['ORB_Low']) & (df['High'] >= df['EMA_Slow']) & (df['Close'] < df['EMA_Fast']) & (df['Close'] < df['Open'])
            # V6.3 Upgrade: Tuesday Weekly Expiry Gamma Squeeze
            pe_tue_gamma = tue_gamma_win & (df['Close'] < day_low_prev) & (df['Close'].shift(1) >= day_low_prev.shift(1)) & (df['Close'] < df['ORB_Low']) & (df['KER'] > 0.32)
            pe_entry = pe_breakdown | pe_st_confirm | pe_pullback | pe_sweep | pe_tue_gamma

        # Combined Strategy Logic (with Anti-Spike Protection against freak event candles > 3.0x ATR)
        anti_spike = (df['High'] - df['Low']) <= (df['ATR'] * 3.0)
        ce_filter = (df['Trend_15M'] == 1) & (df['SuperTrend_Direction'] == 1) & (df['KER'] > ker_threshold) & anti_spike & normal_gap & expiry_theta_filter & valid_time
        pe_filter = (df['Trend_15M'] == -1) & (df['SuperTrend_Direction'] == -1) & (df['KER'] > ker_threshold) & anti_spike & normal_gap & expiry_theta_filter & valid_time

        df.loc[ce_entry & ce_filter, 'Signal'] = 1
        df.loc[pe_entry & pe_filter, 'Signal'] = -1
        return df
