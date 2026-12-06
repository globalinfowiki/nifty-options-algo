"""
Pure File-Based State Persistence (Zero External Database):
- Stores runtime_config, scanner_state, active_paper_trade, paper_trades_history,
  live_trade_journal, live_scan_history, and activity_log in atomic local JSON/CSV files.
- Supports 1-click JSON export (/api/backup) and restore (/api/restore), plus pre-commit
  sync via sync_live_backup.py so live data is never lost when pushing commits.
"""
import os
import json
import threading
from datetime import datetime, timedelta
import pytz

IST = pytz.timezone("Asia/Kolkata")
BASE_DIR = os.path.dirname(__file__)
DATA_DIR = os.path.join(BASE_DIR, "data")
RUNTIME_CONFIG_FILE = os.path.join(BASE_DIR, "runtime_config.json")
_WRITE_LOCK = threading.Lock()


def _atomic_write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with _WRITE_LOCK:
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp_path, path)
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass


class StatePersistence:
    """Thread-safe atomic JSON/CSV file persistence with backup & restore support."""

    def _local_path(self, key):
        if key == "runtime_config":
            return RUNTIME_CONFIG_FILE
        return os.path.join(DATA_DIR, f"{key}.json")

    def _read_csv_records(self, filename):
        import pandas as pd
        path = os.path.join(DATA_DIR, filename)
        if os.path.exists(path):
            try:
                df = pd.read_csv(path)
                if not df.empty:
                    return df.to_dict(orient="records")
            except Exception:
                pass
        return []

    def get_json(self, key, default=None):
        path = self._local_path(key)
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return default

    def set_json(self, key, value):
        try:
            _atomic_write_json(self._local_path(key), value)
            return True
        except Exception as e:
            print(f"[Persistence Write Error ({key})] {e}")
            return False

    def get_list(self, key, legacy_csv=None):
        val = self.get_json(key)
        if isinstance(val, list):
            return val
        if legacy_csv:
            records = self._read_csv_records(legacy_csv)
            if records:
                return records
        return []

    def append_to_list(self, key, record, max_items=None, prepend=False, legacy_csv=None):
        items = self.get_list(key, legacy_csv=legacy_csv)
        if prepend:
            items.insert(0, record)
            if max_items:
                items = items[:max_items]
        else:
            items.append(record)
            if max_items:
                items = items[-max_items:]
        self.set_json(key, items)
        return items

    def export_backup(self):
        return {
            "exported_at_ist": datetime.now(IST).isoformat(),
            "runtime_config": self.get_json("runtime_config"),
            "scanner_state": self.get_json("scanner_state"),
            "active_paper_trade": self.get_json("active_paper_trade"),
            "paper_trades_history": self.get_list("paper_trades_history", legacy_csv="paper_trades_history.csv"),
            "live_trade_journal": self.get_list("live_trade_journal", legacy_csv="live_trade_journal.csv"),
            "live_scan_history": self.get_list("live_scan_history", legacy_csv="live_scan_history.csv"),
            "activity_log": self.get_list("activity_log"),
        }

    def restore_backup(self, payload):
        restored_keys = []
        valid_keys = [
            "runtime_config",
            "scanner_state",
            "active_paper_trade",
            "paper_trades_history",
            "live_trade_journal",
            "live_scan_history",
            "activity_log",
        ]
        for k in valid_keys:
            if k in payload and payload[k] is not None:
                self.set_json(k, payload[k])
                restored_keys.append(k)
        return restored_keys

    def _prune_by_days(self, records, date_keys, keep_days):
        """Retains only records from the last `keep_days` calendar days."""
        cutoff = (datetime.now(IST) - timedelta(days=keep_days)).strftime("%Y-%m-%d")
        kept = []
        for r in records:
            date_val = ""
            for dk in date_keys:
                if r.get(dk):
                    date_val = str(r[dk])[:10]
                    break
            if not date_val or date_val >= cutoff:
                kept.append(r)
        return kept

    def cleanup_old_data(self, scan_days=7, trade_days=30):
        """
        Render Free-Tier Retention Policy:
        - Keeps 7 days of raw 5-min scans (~525 rows max)
        - Keeps 30 days of executed Paper Trades & Signal Logs
        - Caps Activity Log at latest 50 events
        Prunes older entries from both JSON and CSV files to stay lightweight.
        """
        removed = {}
        specs = [
            ("live_scan_history", "live_scan_history.csv", ["timestamp", "candle_time"], scan_days),
            ("paper_trades_history", "paper_trades_history.csv", ["entry_time", "exit_time"], trade_days),
            ("live_trade_journal", "live_trade_journal.csv", ["timestamp", "candle_time"], trade_days),
        ]
        for key, csv_name, date_keys, days in specs:
            items = self.get_list(key, legacy_csv=csv_name)
            pruned = self._prune_by_days(items, date_keys, days)
            diff = len(items) - len(pruned)
            if diff > 0 or not self.get_json(key):
                self.set_json(key, pruned)
                csv_path = os.path.join(DATA_DIR, csv_name)
                if os.path.exists(csv_path):
                    import pandas as pd
                    try:
                        pd.DataFrame(pruned).to_csv(csv_path, index=False) if pruned else os.remove(csv_path)
                    except Exception:
                        pass
            removed[key] = max(0, diff)

        act = self.get_list("activity_log")
        if len(act) > 50:
            self.set_json("activity_log", act[:50])
            removed["activity_log"] = len(act) - 50
        else:
            removed["activity_log"] = 0
        return removed


persistence = StatePersistence()
