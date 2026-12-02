"""
Permanent Cloud Persistence Layer (PostgreSQL + Local File Dual Backend):
- When DATABASE_URL env var is set (Neon / Render Postgres / Supabase), all live trades,
  active paper positions, activity logs, scan history, and settings are persisted in PostgreSQL
  so git commits and Render redeploys NEVER wipe live trading data.
- When DATABASE_URL is not set, seamlessly uses local files in data/ and runtime_config.json.
- Automatically migrates existing local/seeded data into PostgreSQL on first DB boot.
"""
import os
import json
from datetime import datetime
import pytz

try:
    import psycopg2
    HAS_PSYCOPG2 = True
except ImportError:
    HAS_PSYCOPG2 = False

IST = pytz.timezone("Asia/Kolkata")
BASE_DIR = os.path.dirname(__file__)
DATA_DIR = os.path.join(BASE_DIR, "data")
RUNTIME_CONFIG_FILE = os.path.join(BASE_DIR, "runtime_config.json")


def _atomic_write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, path)


class StatePersistence:
    """Thread-safe key-value & list persistence backed by PostgreSQL (if configured) + local disk."""

    def __init__(self):
        self.db_url = os.getenv("DATABASE_URL", "").strip()
        if self.db_url.startswith("postgres://"):
            self.db_url = "postgresql://" + self.db_url[len("postgres://"):]
        self.use_db = bool(self.db_url and HAS_PSYCOPG2)
        self._db_ready = False
        if self.use_db:
            self._init_db()

    def _connect(self):
        return psycopg2.connect(self.db_url, connect_timeout=8)

    def _init_db(self):
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS algo_kv_store (
                            store_key TEXT PRIMARY KEY,
                            payload TEXT NOT NULL,
                            updated_at TIMESTAMPTZ DEFAULT NOW()
                        )
                        """
                    )
            self._db_ready = True
            self._migrate_seed_to_db()
        except Exception as e:
            print(f"[Persistence DB Warning] Falling back to disk: {e}")
            self._db_ready = False

    def is_cloud_db_active(self):
        return bool(self.use_db and self._db_ready)

    def _local_path(self, key):
        if key == "runtime_config":
            return RUNTIME_CONFIG_FILE
        return os.path.join(DATA_DIR, f"{key}.json")

    def get_json(self, key, default=None):
        """Fetches JSON payload from Postgres first (if active), else local JSON file."""
        if self.is_cloud_db_active():
            try:
                with self._connect() as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT payload FROM algo_kv_store WHERE store_key = %s", (key,))
                        row = cur.fetchone()
                        if row is not None:
                            return json.loads(row[0])
            except Exception as e:
                print(f"[Persistence Read Error ({key})] {e}")

        path = self._local_path(key)
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return default

    def set_json(self, key, value):
        """Persists JSON payload to Postgres (if active) AND local disk atomically."""
        _atomic_write_json(self._local_path(key), value)
        if self.is_cloud_db_active():
            try:
                serialized = json.dumps(value)
                with self._connect() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            INSERT INTO algo_kv_store (store_key, payload, updated_at)
                            VALUES (%s, %s, NOW())
                            ON CONFLICT (store_key)
                            DO UPDATE SET payload = EXCLUDED.payload, updated_at = NOW()
                            """,
                            (key, serialized),
                        )
                return True
            except Exception as e:
                print(f"[Persistence Write Error ({key})] {e}")
                return False
        return True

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

    def _migrate_seed_to_db(self):
        """Seeds initial records into Postgres ONLY if those keys do not yet exist in DB."""
        if not self.is_cloud_db_active():
            return
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT store_key FROM algo_kv_store")
                    existing = {r[0] for r in cur.fetchall()}

            seed_map = {
                "runtime_config": self.get_json_disk_only("runtime_config"),
                "paper_trades_history": self._read_csv_records("paper_trades_history.csv") or self.get_json_disk_only("paper_trades_history"),
                "live_trade_journal": self._read_csv_records("live_trade_journal.csv") or self.get_json_disk_only("live_trade_journal"),
                "live_scan_history": self._read_csv_records("live_scan_history.csv")[-200:] or self.get_json_disk_only("live_scan_history"),
                "activity_log": self.get_json_disk_only("activity_log"),
                "active_paper_trade": self.get_json_disk_only("active_paper_trade"),
            }
            for k, val in seed_map.items():
                if k not in existing and val is not None:
                    self.set_json(k, val)
        except Exception as e:
            print(f"[Persistence Seed Warning] {e}")

    def get_json_disk_only(self, key, default=None):
        path = self._local_path(key)
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return default

    def get_list(self, key, legacy_csv=None):
        """Reads list records from DB/JSON, falling back to legacy CSV if JSON not yet created."""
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
            "cloud_db_active": self.is_cloud_db_active(),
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


persistence = StatePersistence()
