"""
Data Loader module: Downloads historical OHLCV data using yfinance or loads local CSVs.
"""
import os
import time
import pandas as pd
import numpy as np
import yfinance as yf
from datetime import datetime, timedelta

class MarketDataLoader:
    def __init__(self, instrument="NIFTY", timeframe="5m"):
        self.instrument = instrument
        self.timeframe = timeframe
        self.symbol_map = {
            "NIFTY": "^NSEI",
            "BANKNIFTY": "^NSEBANK"
        }
        self.ticker_symbol = self.symbol_map.get(instrument, "^NSEI")
        self._vix_cache = {"iv": None, "fetched_at": None}

    def fetch_live_vix(self, default_iv=0.14, ttl_minutes=30):
        """
        Fetches latest India VIX (^INDIAVIX) as annualized implied volatility (e.g. 15.31 -> 0.1531).
        Uses an in-memory TTL cache to avoid redundant network requests on 5-minute scans.
        """
        now = datetime.now()
        cached_iv = self._vix_cache.get("iv")
        fetched_at = self._vix_cache.get("fetched_at")
        if cached_iv is not None and fetched_at is not None:
            if (now - fetched_at).total_seconds() < ttl_minutes * 60:
                return cached_iv

        try:
            vix_df = yf.download("^INDIAVIX", period="5d", interval="1d", progress=False)
            if not vix_df.empty and "Close" in vix_df.columns:
                raw_close = vix_df["Close"].dropna().iloc[-1]
                vix_val = float(raw_close.iloc[0]) if hasattr(raw_close, "iloc") else float(raw_close)
                iv = round(max(0.08, min(0.60, vix_val / 100.0)), 4)
                self._vix_cache = {"iv": iv, "fetched_at": now}
                return iv
        except Exception as e:
            print(f"[Data] India VIX fetch fallback to default ({default_iv}): {e}")

        return cached_iv if cached_iv is not None else default_iv

    def fetch_data(self, period="60d", interval="5m", cache_file=None, allow_synthetic=False):
        """
        Fetches intraday data. yfinance allows up to 60 days of 5m intraday data.
        For 1-year historical testing, daily or aggregated resampled data can also be evaluated.
        """
        if cache_file and os.path.exists(cache_file):
            print(f"[Data] Loading cached data from {cache_file}...")
            df = pd.read_csv(cache_file, index_col=0, parse_dates=True)
            return df

        print(f"[Data] Fetching {self.ticker_symbol} from Yahoo Finance (Period: {period}, Interval: {interval})...")
        try:
            df = pd.DataFrame()
            for attempt in range(3):
                try:
                    if attempt < 2:
                        df = yf.download(
                            tickers=self.ticker_symbol,
                            period=period,
                            interval=interval,
                            progress=False,
                            auto_adjust=True
                        )
                    else:
                        # Secondary fallback via Ticker.history() if yf.download returns empty
                        df = yf.Ticker(self.ticker_symbol).history(
                            period=period,
                            interval=interval,
                            auto_adjust=True
                        )
                    if df is not None and not df.empty:
                        break
                except Exception as inner_e:
                    print(f"[Data Retry {attempt + 1}/3] {inner_e}")
                if attempt < 2:
                    time.sleep(1.5)

            if df is None or df.empty:
                raise ValueError("Empty market dataframe returned after 3 retries")

            # Flatten multi-index columns if returned by yfinance
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)

            df.columns = [col.capitalize() for col in df.columns]
            ohlcv_cols = [c for c in ["Open", "High", "Low", "Close", "Volume"] if c in df.columns]
            df = df[ohlcv_cols].dropna()

            # Ensure index has timezone handling or is converted to IST
            if df.index.tz is not None:
                df.index = df.index.tz_convert('Asia/Kolkata')
            else:
                df.index = df.index.tz_localize('UTC').tz_convert('Asia/Kolkata')

            if cache_file:
                os.makedirs(os.path.dirname(os.path.abspath(cache_file)), exist_ok=True)
                df.to_csv(cache_file)
                print(f"[Data] Saved cache to {cache_file}")

            return df
        except Exception as e:
            if allow_synthetic:
                print(f"[Data Error] Failed to fetch data: {e}. Generating high-fidelity synthetic Nifty data for testing.")
                return self.generate_synthetic_intraday_data()
            else:
                print(f"[Data Error] Live data fetch failed: {e}. Returning empty dataset to protect against false live signals.")
                return pd.DataFrame()

    def generate_synthetic_intraday_data(self, days=60):
        """
        Generates realistic synthetic 5-minute Nifty 50 data based on GBM and Intraday Volatility curve.
        Used as fallback or sandbox testing.
        """
        np.random.seed(42)
        start_date = datetime.now() - timedelta(days=days)
        timestamps = []
        current_date = start_date
        
        while current_date <= datetime.now():
            if current_date.weekday() < 5:  # Monday to Friday
                market_open = current_date.replace(hour=9, minute=15, second=0, microsecond=0)
                for i in range(75):  # 75 5-min bars between 9:15 and 15:30
                    timestamps.append(market_open + timedelta(minutes=5 * i))
            current_date += timedelta(days=1)

        n = len(timestamps)
        base_price = 24000.0
        # Drift and volatility
        returns = np.random.normal(0.00005, 0.0018, n)
        price_series = base_price * np.exp(np.cumsum(returns))
        
        high = price_series * (1 + np.abs(np.random.normal(0, 0.0008, n)))
        low = price_series * (1 - np.abs(np.random.normal(0, 0.0008, n)))
        open_p = price_series + np.random.normal(0, 10, n)
        close_p = price_series
        volume = np.random.randint(50000, 300000, n)

        df = pd.DataFrame({
            'Open': open_p,
            'High': high,
            'Low': low,
            'Close': close_p,
            'Volume': volume
        }, index=pd.to_datetime(timestamps))
        
        return df
